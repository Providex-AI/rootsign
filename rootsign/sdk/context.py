"""SessionContext — per-session sequence counter for ACTION_RECORDs.

`sequence_number` is part of the canonical hash spec (ADR-001) and must be
strictly monotonic within a session. The decorator does not trust timestamps
for ordering (clock skew, simultaneous tool calls). This context owns the
counter and serialises increments through an asyncio.Lock so concurrent
@trace-decorated coroutines never collide on the next value.

It also owns the session's call lifecycle (ADR-016 amendment): open, then
closing (no new calls; those running finish and record), then closed (nothing
more is recorded). Without it a call that outlived its session wrote after the
seal, and an honest session verified TAMPERED.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from rootsign.errors import SessionClosedError

if TYPE_CHECKING:
    from rootsign.sdk.client import IngestClient


class _Call:
    """One recorded call in flight: whether its ACTION_RECORD has been counted yet."""

    __slots__ = ("counted",)

    def __init__(self, *, counted: bool) -> None:
        self.counted = counted


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


@dataclass
class SessionContext:
    agent_id: UUID
    session_id: UUID = field(default_factory=uuid4)
    _sequence: int = field(default=0, init=False, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _session_open_emitted: bool = field(default=False, init=False, repr=False)
    # Single-slot pending Decision id (ADR-008). Set by record_decision();
    # consumed and cleared atomically by _emit_action_record /
    # _emit_hitl_action via _consume_pending_decision_id(). One Decision
    # links to one Action — second record_decision without an intervening
    # tool call overwrites the slot.
    _pending_decision_id: UUID | None = field(default=None, init=False, repr=False)
    # Call lifecycle: "open" -> "closing" -> "closed". A threading lock, not
    # the asyncio one: a LangGraph sync call runs its record on a worker
    # thread's loop (`_async_bridge._run_sync`), and the close waits on this
    # one. `_running` counts calls in flight; `_uncounted`, those of them whose
    # ACTION_RECORD has not been counted yet.
    _state: str = field(default="open", init=False, repr=False)
    _running: int = field(default=0, init=False, repr=False)
    _uncounted: int = field(default=0, init=False, repr=False)
    _calls: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = field(
        default_factory=list, init=False, repr=False
    )

    async def next_sequence(self) -> int:
        """Atomically increment and return the next sequence number.

        The lock guards against two concurrent tool calls (e.g. parallel
        LangGraph branches) racing on the same counter.
        """
        with self._calls:
            self._sequence += 1
            return self._sequence

    def _begin_call(self, what: str, *, action: bool = True) -> _Call:
        """Admit one call into the session, or raise if the session has closed.

        Raised before the tool runs. `action=False` is for a decision: it is
        waited for at the close but is not one of the actions the seal counts.
        """
        with self._calls:
            if self._state != "open":
                raise SessionClosedError(
                    f"session {self.session_id} has closed, so {what} cannot be recorded "
                    "in it. A recorded call must start inside its `async with "
                    "rootsign.session(...)` block; work that outlives the block needs a "
                    "session of its own."
                )
            self._running += 1
            if action:
                self._uncounted += 1
            return _Call(counted=not action)

    def _count_action(self, call: _Call | None) -> bool:
        """Count a call's ACTION_RECORD as attempted; False once the session has closed.

        Counted before the write, whatever the store then does with it: the
        seal's final_sequence is the SDK's count of the actions the session
        had (ADR-016 amendment). A call the close already counted as missing
        gets False, and its record is not written.
        """
        with self._calls:
            if call is not None and not call.counted:
                call.counted = True
                self._uncounted -= 1
            if self._state == "closed":
                return False
            self._sequence += 1
            return True

    def _end_call(self, call: _Call) -> None:
        """Release a call. One that ended before its record was attempted is not counted."""
        with self._calls:
            self._running -= 1
            if not call.counted:
                call.counted = True
                self._uncounted -= 1
            waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []
            if self._running == 0:
                waiters, self._waiters = self._waiters, []
        for loop, waiter in waiters:
            loop.call_soon_threadsafe(_wake, waiter)

    async def _close_calls(self, timeout: float) -> int:
        """Stop new calls, wait up to `timeout` seconds for running ones, then close.

        Returns how many calls were still running with no ACTION_RECORD
        counted: the session counts them as missing. Cancellation while
        waiting propagates; the caller then closes with `_close_now()`.
        """
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] | None = None
        with self._calls:
            self._state = "closing"
            if self._running and timeout > 0:
                waiter = loop.create_future()
                self._waiters.append((loop, waiter))
        if waiter is not None:
            try:
                await asyncio.wait_for(waiter, timeout)
            except TimeoutError:
                # The wait ran out. Calls still running are not waited for any
                # longer: the close counts them as missing, below.
                pass
        return self._close_now()

    def _close_now(self) -> int:
        """Close without waiting; see `_close_calls`."""
        with self._calls:
            self._state = "closed"
            self._waiters.clear()
            return self._uncounted

    async def mark_session_open(self) -> bool:
        """Atomically claim the right to emit SESSION_OPEN.

        Returns True the first time it's called for this context (the caller
        should emit SESSION_OPEN), False on every subsequent call. Used by
        `rootsign.session(...)` to be safely re-entrant if a caller decides
        to also open the session manually.
        """
        async with self._lock:
            if self._session_open_emitted:
                return False
            self._session_open_emitted = True
            return True

    async def record_decision(
        self,
        *,
        selected_action: str,
        reasoning_summary: str | None = None,
        confidence: float | None = None,
        alternatives_considered: list[str] | None = None,
        ingest_client: IngestClient | None = None,
    ) -> UUID | None:
        """Emit a DECISION_RECORD and stash decision_id as the pending slot.

        The next ACTION_RECORD emitted from this context — via either the
        auto-authorized `_emit_action_record` path or the HiTL
        `_emit_hitl_action` path — consumes the slot and includes the
        decision_id in its payload. Silent no-op when CAPTURE_DECISIONS is
        False so the same codebase can ship to capture-on and capture-off
        environments without call-site conditionals. See ADR-008.

        `ingest_client` may be omitted inside an `async with
        rootsign.session(...)` — it then resolves from the ambient session
        (ADR-012). Explicit wins. Resolution happens only on the capture-on
        path, so the no-op path needs no session client.

        Keyword-only signature (Sprint 4 Flag 1).

        Raises `SessionClosedError` once the session has closed, with capture
        on or off, so code behaves the same in both environments.
        """
        call = self._begin_call("a decision", action=False)
        try:
            return await self._record_decision(
                selected_action=selected_action,
                reasoning_summary=reasoning_summary,
                confidence=confidence,
                alternatives_considered=alternatives_considered,
                ingest_client=ingest_client,
            )
        finally:
            self._end_call(call)

    async def _record_decision(
        self,
        *,
        selected_action: str,
        reasoning_summary: str | None,
        confidence: float | None,
        alternatives_considered: list[str] | None,
        ingest_client: IngestClient | None,
    ) -> UUID | None:
        # Read like every other setting: from init() if it ran, else now.
        from rootsign.sdk.facade import _active_settings

        if not _active_settings().CAPTURE_DECISIONS:
            return None

        from rootsign.sdk.facade import _resolve_ctx_client

        # `self` is already the context; only the client needs resolving.
        _, ingest_client = _resolve_ctx_client(self, ingest_client, surface="record_decision")

        # _emit_decision_record is only imported on the capture-on path so
        # the no-op path stays free of dependency on the helper.
        from rootsign.sdk.decorator import _emit_decision_record

        decision_id = await _emit_decision_record(
            client=ingest_client,
            ctx=self,
            selected_action=selected_action,
            reasoning_summary=reasoning_summary,
            confidence=confidence,
            alternatives_considered=alternatives_considered or [],
        )
        async with self._lock:
            self._pending_decision_id = decision_id
        return decision_id

    async def _consume_pending_decision_id(self) -> UUID | None:
        """Read and atomically clear the pending decision_id.

        Returns the pending value on first call after `record_decision()`,
        then `None` until the next `record_decision()` call. The clear is
        unconditional — partial consumes (e.g. error path mid-action) still
        clear the slot, matching the one-Decision-one-Action contract from
        ADR-008.
        """
        async with self._lock:
            decision_id = self._pending_decision_id
            self._pending_decision_id = None
            return decision_id

    @property
    def current_sequence(self) -> int:
        """Last issued sequence number. 0 means no Actions emitted yet."""
        return self._sequence

    @property
    def session_open_emitted(self) -> bool:
        """True once SESSION_OPEN has been claimed via `mark_session_open()`."""
        return self._session_open_emitted
