"""`rootsign.session(...)` — async context manager for a tamper-evident session.

Auto-emits a SESSION_OPEN envelope on enter and a SESSION_CLOSE envelope on
exit (status=`completed` on clean exit, `failed` when the body raised). The
underlying SessionContext is yielded to the caller so it can be passed into
`wrap_tools(..., ctx=ctx, client=client)` or `@rootsign.trace(...)`.

Re-entrancy: `SessionContext.mark_session_open()` is the atomic flag — if a
caller manually emits SESSION_OPEN before entering the context manager, this
will skip the duplicate emit. SESSION_CLOSE always fires on exit.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from rootsign._version import SDK_VERSION
from rootsign.errors import RecordPersistenceError
from rootsign.ingest.schemas import SCHEMA_VERSION, ErrorCode, EventType
from rootsign.sdk.client import IngestClient
from rootsign.sdk.context import SessionContext
from rootsign.sdk.decorator import _warn_if_refused

logger = logging.getLogger("rootsign.sdk.session")


def _raise_if_storage_failure(exc: Exception) -> None:
    """Fail closed, as a RootSignError, when the session cannot be opened.

    This used to raise whatever the storage layer raised (`PermissionError`
    from an unwritable data folder, `OSError` from a database that is down),
    which `except RootSignError` did not catch. Failing open is not safe here:
    a record lost mid-session leaves a gap `verify` reports as INCOMPLETE, but a
    session that never opened leaves no file and no evidence anything was
    missed. Setup mistakes (no `init()`, a missing extra) keep their own errors.
    """
    from rootsign._cli_db import is_database_error
    from rootsign.errors import RecordPersistenceError

    if is_database_error(exc):
        raise RecordPersistenceError(
            f"session could not be opened ({type(exc).__name__}: {exc}). "
            "Nothing was recorded, and the session body did not run."
        ) from exc


#: Registry codes that mean a record was not delivered, rather than refused:
#: the "retryable transient errors" of the error registry. One that reaches
#: `session()` is the cloud transport's own account of a record it could
#: neither send nor spool, which ROOTSIGN_ON_RECORD_LOSS governs.
_UNDELIVERED = frozenset(
    {
        ErrorCode.STORE_UNAVAILABLE,
        ErrorCode.WRITE_TIMEOUT,
        ErrorCode.RATE_LIMITED,
        ErrorCode.INTERNAL_ERROR,
    }
)


def _raise_if_open_refused(response: Any, record: str) -> None:
    """Fail closed when the store refuses SESSION_OPEN.

    A refused open is a session that never opened, the same as one whose open
    could not be written (above). Running the body anyway only made the store
    refuse every record in it too (SESSION_NOT_FOUND), while the run looked
    healthy: an unknown agent ID, or a rejected API key on the cloud transport.
    An open that was not delivered is not a refusal: it is logged, and the
    agent keeps running under the default ROOTSIGN_ON_RECORD_LOSS=warn.
    """
    if getattr(response, "status", None) != "rejected":
        return
    code = getattr(response, "error_code", None)
    if code in _UNDELIVERED:
        _warn_if_refused(response, record)
        return
    from rootsign.errors import RecordPersistenceError

    raise RecordPersistenceError(
        "session could not be opened (the store refused SESSION_OPEN: "
        f"{getattr(code, 'value', code)}: {getattr(response, 'error_message', '')}). "
        "Nothing was recorded, and the session body did not run."
    )


async def _close_quietly(facade: Any, client: IngestClient) -> None:
    """Close a client `session()` built itself; never mask the original error."""
    try:
        await facade._maybe_close(client)
    except Exception as close_err:  # noqa: BLE001
        logger.warning("rootsign: closing the session's client failed: %s", close_err)


# SCHEMA_VERSION comes from rootsign.ingest.schemas (imported above) — one
# definition of the wire version, next to the schema it versions.


def _envelope_base(
    *,
    agent_id: UUID,
    session_id: UUID,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "sdk_version": SDK_VERSION,
        "agent_id": str(agent_id),
        "session_id": str(session_id),
    }


@contextlib.asynccontextmanager
async def session(
    *,
    agent_id: UUID | None = None,
    client: IngestClient | None = None,
    objective: str | None = None,
    user_id: str | None = None,
) -> AsyncIterator[SessionContext]:
    """Open a rootsign session that auto-bounds SESSION_OPEN / SESSION_CLOSE.

    Facade form (ADR-012) — `rootsign.init()` supplies the agent and backend::

        rootsign.init(agent="invoice-agent")

        async with rootsign.session(objective="process batch"):
            tools = rootsign.wrap_tools([my_tool])   # implicit ctx + client

    Explicit form — unchanged, and still what tests and multi-agent processes
    should use::

        async with rootsign.session(agent_id=..., client=client) as ctx:
            tools = rootsign.wrap_tools([my_tool], ctx=ctx, client=client)

    Args:
        agent_id: The registered agent's UUID. Use `rootsign.register_agent`
            once to create it. Omit it to have the agent get-or-created lazily
            from `rootsign.init()`'s config on entry (ADR-012 Decision 2 — this
            is where init()'s deferred I/O happens).
        client: An IngestClient (typically a LocalIngestClient bound to your DB
            session). The SESSION_OPEN/CLOSE envelopes flow through this. Omit
            it to have the backend's client built from `init()`'s config; a
            client this function builds itself is also closed on exit, while a
            caller-supplied one is left alone.
        objective: Free-text description of what the agent is being asked to
            do. Persisted on the Session record.
        user_id: Logical end-user identifier, if your application has one.

    While the body runs, `(ctx, client)` is published to a ContextVar so
    `wrap_tools` / `@trace` / the MCP proxy resolve it implicitly. The
    ContextVar is always reset on exit. Concurrent sessions in one process stay
    isolated — each task sees only its own.

    The yielded SessionContext exposes `.session_id`, `.agent_id`, and the
    monotonic sequence counter.

    When the body ends the session stops admitting calls, waits up to
    `ROOTSIGN_SESSION_CLOSE_TIMEOUT` seconds for the traced calls and decisions
    still running in it (a task started inside the block, say), and then
    writes SESSION_CLOSE, so their records land inside the seal. A call still
    running after that is counted as missing, and the session verifies
    INCOMPLETE. A task created on the block's last line gets one turn of the
    event loop to start its call first. A body interrupted by Ctrl-C or
    cancellation closes without waiting. Afterwards a traced call or `record_decision()` on the session
    raises `SessionClosedError` before anything runs (ADR-016 amendment).

    Raises:
        RootSignNotInitializedError: neither `rootsign.init()` was called nor
            both `agent_id=` and `client=` were passed.
        RecordPersistenceError: the session could not be opened, because the
            agent could not be registered, its SESSION_OPEN could not be
            written (a data folder that is not writable, a database that is
            down), or the store refused it (an agent ID it does not know).
            Raised before the body runs, chained from the storage error when
            there is one.
    """
    from rootsign.sdk import facade

    owns_client = False
    try:
        if agent_id is None or client is None:
            config = facade.get_init_config()
            if config is None:
                from rootsign.errors import RootSignNotInitializedError

                raise RootSignNotInitializedError("rootsign.session()")
            if agent_id is None:
                agent_id = await facade._resolve_agent_id(config)
            if client is None:
                client = facade._build_client(config)
                owns_client = True

        ctx = SessionContext(agent_id=agent_id)
        base = _envelope_base(agent_id=agent_id, session_id=ctx.session_id)

        should_open = await ctx.mark_session_open()
        if should_open:
            response = await client.handle(
                {
                    **base,
                    "event_type": EventType.SESSION_OPEN.value,
                    "event_id": str(uuid4()),
                    "emitted_at": datetime.now(timezone.utc).isoformat(),
                    "payload": {
                        "objective": objective,
                        "user_id": user_id,
                    },
                }
            )
            _raise_if_open_refused(response, f"SESSION_OPEN for session {ctx.session_id}")
    except Exception as exc:
        if owns_client:
            await _close_quietly(facade, client)
        _raise_if_storage_failure(exc)
        raise

    close_status = "completed"
    interrupted = False
    # Publish (ctx, client) for implicit resolution by the tracers (ADR-012
    # Decision 3). Set AFTER SESSION_OPEN so nothing can emit an ACTION_RECORD
    # into a session that hasn't been opened yet. Always reset in the finally —
    # a leaked token shows up as cross-test pollution.
    ambient_token = facade._set_current_session(ctx, client)
    try:
        yield ctx
    except BaseException as exc:
        close_status = "failed"
        # Ctrl-C, cancellation, SystemExit: nobody should wait on the close.
        interrupted = not isinstance(exc, Exception)
        raise
    finally:
        facade._reset_current_session(ambient_token)
        # Close the door on calls before anything is flushed or sealed: no new
        # ones, and those still running get to finish and record (ADR-016
        # amendment). One still running after the wait is counted as missing
        # rather than written after the seal, where it would read as tampering.
        cancelled: asyncio.CancelledError | None = None
        try:
            timeout = 0.0 if interrupted else facade._active_settings().SESSION_CLOSE_TIMEOUT
            if not interrupted:
                # One turn of the event loop first, while the session still
                # admits calls: a task created on the block's last line has not
                # started yet, and its call would otherwise be refused. A task
                # that awaits something else before its call still is.
                await asyncio.sleep(0)
            missing = await ctx._close_calls(timeout)
        except asyncio.CancelledError as exc:
            # Cancelled while waiting: close now, and let the cancellation
            # through once the close is written.
            cancelled = exc
            missing = ctx._close_now()
        if missing:
            logger.warning(
                "rootsign: session %s closed with %d tool call(s) still running; their "
                "records will not be written, and the session verifies INCOMPLETE",
                ctx.session_id,
                missing,
            )
        # Flush any buffered ACTION_RECORDs BEFORE emitting SESSION_CLOSE so
        # every action is persisted ahead of the session's terminal record
        # (ADR-009 Decision 5). Duck-typed — works with any client exposing
        # flush(), no IngestClient ABC change. Belt-and-suspenders with the
        # BufferedIngestClient passthrough path, which already flushes ahead
        # of a SESSION_CLOSE envelope; this also covers future clients that
        # buffer terminal records or change that ordering. Best-effort:
        # a flush failure is logged, never raised, and never blocks the
        # SESSION_CLOSE emit (ADR-002 failure isolation).
        flush = getattr(client, "flush", None)
        if callable(flush):
            try:
                await flush()
            except Exception as flush_err:  # noqa: BLE001
                logger.warning(
                    "rootsign pre-close flush failed for session %s: %s",
                    ctx.session_id,
                    flush_err,
                )
        # Best-effort SESSION_CLOSE — log but never swallow the original
        # exception from inside the `with` body. Under ON_RECORD_LOSS=fail a
        # close that was lost is raised once the body has finished cleanly.
        lost_close = None
        try:
            response = await client.handle(
                {
                    **base,
                    "event_type": EventType.SESSION_CLOSE.value,
                    "event_id": str(uuid4()),
                    "emitted_at": datetime.now(timezone.utc).isoformat(),
                    "payload": {
                        "status": close_status,
                        "metadata": {"total_actions": ctx.current_sequence + missing},
                    },
                }
            )
            _warn_if_refused(response, f"SESSION_CLOSE for session {ctx.session_id}")
        except RecordPersistenceError as lost:
            lost_close = lost
            logger.warning(
                "rootsign SESSION_CLOSE could not be persisted for session %s: %s",
                ctx.session_id,
                lost,
            )
        except Exception as close_err:  # noqa: BLE001
            logger.warning(
                "rootsign SESSION_CLOSE emit failed for session %s: %s",
                ctx.session_id,
                close_err,
            )
        # Only a client this function built is ours to close — a caller-supplied
        # one outlives the session by contract.
        if owns_client:
            await facade._maybe_close(client)
        if cancelled is not None:
            raise cancelled
        if lost_close is not None and close_status == "completed":
            raise lost_close
