"""@rootsign.trace — wraps a tool call and emits an ACTION_RECORD per call.

The decorator routes by callable shape:

  * LangChain `BaseTool` → `LangGraphTracer.wrap_tool` (ADR-004). The wrapped
    tool stays a `BaseTool` so it's a drop-in for `ToolNode([...])`.
  * CrewAI tool (duck-typed `.name: str` + `._run: callable`) →
    `CrewAITracer.wrap_tool` (ADR-005). Checked AFTER LangChain because
    LangChain's `StructuredTool` also satisfies the CrewAI shape.
  * Plain async/sync callable → the framework-agnostic wrapper retained from
    Sprint 1 — same envelope shape, same failure-isolation rule.

Failure isolation (ADR-002):
  The wrapped function's success/failure is the ONLY thing that bubbles up.
  Ingest errors are logged at WARNING and swallowed; the Sprint 3 WAL drain
  turns those warnings into eventual delivery.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from rootsign._version import SDK_VERSION
from rootsign.errors import (
    HiTLPersistenceError,
    RecordPersistenceError,
    postgres_extra_required,
)
from pydantic import ValidationError

from rootsign.ingest.schemas import (
    SCHEMA_VERSION,
    DecisionRecordPayload,
    EventType,
    IngestResponse,
)
from rootsign.sdk.client import IngestClient
from rootsign.sdk.context import SessionContext, _Call
from rootsign.sdk.hashing import compute_payload_hash
from rootsign.sdk.redaction import RedactionConfig

logger = logging.getLogger("rootsign.sdk")

#: Why a held call stops when its pending ACTION_RECORD was not stored. The
#: ingest failure itself is already logged at WARNING by `_try_ingest`.
_PENDING_NOT_STORED = (
    "the pending action record was not stored (the cause is logged above at WARNING)"
)

# SCHEMA_VERSION is re-exported from rootsign.ingest.schemas — the wire version
# belongs with the wire schema, and two copies of it drift (it lived here and in
# session.py). Imported above; kept in this module's namespace for callers.

# Cap on a single interpolated log field. A hostile `tool_name` is otherwise an
# unbounded write into the operator's log stream.
_LOG_FIELD_LIMIT = 200


def _log_safe(value: Any, *, limit: int = _LOG_FIELD_LIMIT) -> str:
    """Neutralize control characters before *value* is interpolated into a log record.

    `tool_name` is not always developer-authored. The MCP proxy reads it
    straight off the wire — `params.get("name")` from the inbound `tools/call`
    JSON-RPC body (`rootsign/mcp/proxy.py:86`) — so a caller upstream of the
    proxy controls the exact string that lands in RootSign's own operational
    log. Embedded CRLF would let them forge whole log lines, including lines
    that impersonate RootSign's own WARNING output. That matters more here than
    in a typical service: operators read these logs as corroboration alongside
    the hash chain, so a forgeable log stream undercuts the audit story.

    Sanitizing at the sink, not at the source, is deliberate — the ACTION_RECORD
    must keep storing the byte-exact tool name it was called with, or the
    self-hash would no longer bind the real request (ADR-001). Only the log
    rendering is defanged.

    Non-printable characters are escaped rather than dropped so a forgery
    attempt stays visible in the log instead of silently vanishing.

    On the shape of the line-break handling below: the explicit `.replace()`
    calls are load-bearing for static analysis, not just for runtime. CodeQL's
    `py/log-injection` recognizes exactly one sanitizer — a `.replace()` whose
    first argument is the literal `"\\n"` or `"\\r\\n"` (`ReplaceLineBreaksSanitizer`
    in `LogInjectionCustomizations.qll`). The `isprintable()` pass afterwards is
    strictly stronger (it also escapes NUL and ANSI escape sequences), but the
    query cannot see through a generator expression, so expressing the guard
    only that way leaves the alert open on a genuinely-fixed call site. Keeping
    both means the property is enforced at runtime *and* machine-checkable.
    """
    text = str(value)
    if len(text) > limit:
        text = text[:limit] + "...(truncated)"
    # Line breaks first and by name — a newline is the whole attack, since it
    # is what ends one log record and begins a forged one.
    text = text.replace("\r\n", "\\x0d\\x0a").replace("\n", "\\x0a").replace("\r", "\\x0d")
    # Then everything else non-printable: NUL, ANSI escapes, control codes.
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in text)


def _warn_if_refused(response: Any, record: str) -> None:
    """WARN when the store refused a record, which was then stored nowhere.

    An exception from the client is logged at WARNING; a refusal (a response
    with status "rejected") used to reach only DEBUG, so an agent whose records
    were all refused, by a URL with no ingest endpoint behind it or an agent
    ID the store does not know, ran with nothing recorded and nothing said.
    `record` names the record, for example "ACTION_RECORD for tool 'pay'".
    """
    if getattr(response, "status", None) != "rejected":
        return
    code = getattr(response, "error_code", None)
    logger.warning(
        "rootsign: the store refused the %s (%s: %s); it was not recorded",
        _log_safe(record),
        _log_safe(getattr(code, "value", code)),
        _log_safe(getattr(response, "error_message", "")),
    )


def _to_json_safe(value: Any) -> Any:
    """Coerce a value into a JSON-serializable shape for storage + hashing.

    Defangs non-JSON returns (LangChain BaseMessage, dataclasses, arbitrary
    objects) before they reach the JSONB column or `compute_payload_hash`.

    Why this exists: LangGraph's ToolNode invokes tools via the LangChain
    ToolCall envelope (`tool.ainvoke({"name", "args", "id", "type"})`).
    BaseTool then wraps the tool's plain-string return into a `ToolMessage`
    before returning. Without this normalization the ToolMessage trips
    JSONB serialization and the ACTION_RECORD never inserts.

    Behavior:
      * `None`, primitives, JSON-clean dicts/lists/tuples → preserved
        (tuples become lists for spec parity).
      * LangChain BaseMessage duck-types (have both `.content` and `.type`)
        → `{"_message_type": <type>, "content": <recursed content>}` so the
        agent's intent is captured without dragging in private fields like
        `tool_call_id`, `additional_kwargs`, or `usage_metadata`.
      * Anything else → `str(value)` as a last resort so the hash never
        explodes.

    Deterministic by construction — calling it twice on equal inputs
    produces equal outputs, so input/output hashes stay stable.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(v) for v in value]
    content = getattr(value, "content", None)
    msg_type = getattr(value, "type", None)
    if content is not None and isinstance(msg_type, str):
        return {"_message_type": msg_type, "content": _to_json_safe(content)}
    return str(value)


def _is_langchain_tool(func: Any) -> bool:
    """True if *func* is a LangChain BaseTool instance.

    Returns False (never raises) when langchain_core is not installed, so the
    SDK can be used without any framework extras.
    """
    try:
        from langchain_core.tools import BaseTool
    except ImportError:
        return False
    return isinstance(func, BaseTool)


def trace(
    *,
    ingest_client: IngestClient | None = None,
    session_context: SessionContext | None = None,
    tool_name: str | None = None,
    redaction_config: RedactionConfig | None = None,
    require_approval: bool = False,
    approval_context_builder: Callable[[str, dict[str, Any]], dict] | None = None,
    poll_interval_seconds: float = 2.0,
    timeout_seconds: float = 300.0,
) -> Callable[[Any], Any]:
    """Decorator factory. Wraps a callable to emit an ACTION_RECORD per call.

    Args:
        ingest_client: Where to send the envelope. See ADR-002. Omit it to
            resolve the ambient `rootsign.session()` client at call time
            (ADR-012) — the decorator usually runs at import time, before any
            session exists, so resolution is always deferred to invocation.
        session_context: Carries agent_id, session_id, and the monotonic
            sequence counter. A SESSION_OPEN must already have been sent for
            this session_id (use `rootsign.session(...)` to do this
            automatically). Omit it to resolve the ambient session, same as
            `ingest_client`. Explicit arguments always win; when neither is
            available at call time, `RootSignNotInitializedError` is raised.
        tool_name: Logical name for the tool. Defaults to the wrapped
            function's `__name__`. Ignored for the `BaseTool` path since
            LangGraph relies on the original `tool.name`.
        redaction_config: Applied to input args + output before hashing /
            persisting. None ⇒ no redaction.
        require_approval: When True, the tool will not execute until a
            human approves via `rootsign approve <id>` (or the timeout
            fires). The ACTION_RECORD is inserted with
            `authorization_status='pending'` BEFORE the wait; verify_chain
            still sees a complete chain regardless of approval timing
            (ADR-007). Currently supported only for plain async callables —
            the LangGraph/CrewAI paths raise NotImplementedError so users
            get a clear "wrap the underlying tool function" hint rather
            than silently degrading to auto-authorized.
        approval_context_builder: Callable(tool_name, redacted_input) → dict
            building the context the operator sees via
            `rootsign approve --list`. The second arg is the REDACTED
            input payload — never the raw input — because the return
            value is persisted into `approvals.context_presented` and
            must not carry raw PII. Default is
            ``{"tool_name": ..., "input_summary": str(redacted)[:500]}``.
        poll_interval_seconds: HiTLCheckpoint poll cadence. Default 2.0s.
        timeout_seconds: HiTL deadline. After this, the action transitions
            to `timed_out` and `HiTLTimeoutError` is raised. Default 300s.

    Keyword-only signature: matches the Sprint 1 surface so existing call
    sites and tests continue to work unchanged.
    """

    def decorator(func: Any) -> Any:
        if _is_langchain_tool(func):
            if require_approval:
                raise NotImplementedError(
                    "@rootsign.trace(require_approval=True) does not yet wrap "
                    "LangChain BaseTool — wrap the underlying function and "
                    "expose it as a tool from there. Tracking issue: Phase 2."
                )
            # Lazy import — only touched when langchain_core is present.
            from rootsign.sdk.frameworks.langgraph import LangGraphTracer

            return LangGraphTracer.wrap_tool(
                func,
                ctx=session_context,
                client=ingest_client,
                redaction_config=redaction_config,
            )

        # CrewAI tools — duck-typed AFTER the LangChain check because
        # LangChain's StructuredTool also has .name (str) and ._run
        # (callable). See ADR-005.
        from rootsign.sdk.frameworks.crewai import _is_crewai_tool

        if _is_crewai_tool(func):
            if require_approval:
                raise NotImplementedError(
                    "@rootsign.trace(require_approval=True) does not yet wrap "
                    "CrewAI tools — wrap the underlying function and expose "
                    "it as a tool from there. Tracking issue: Phase 2."
                )
            from rootsign.sdk.frameworks.crewai import CrewAITracer

            return CrewAITracer.wrap_tool(
                func,
                ctx=session_context,
                client=ingest_client,
                redaction_config=redaction_config,
            )

        # Plain-callable path (backward compat with Sprint 1 smoke test).
        _tool_name = tool_name or getattr(func, "__name__", "unknown_tool")

        if require_approval:

            @functools.wraps(func)
            async def hitl_wrapper(*args: Any, **kwargs: Any) -> Any:
                # ADR-012: resolve at invocation, not decoration.
                from rootsign.sdk.facade import _resolve_ctx_client

                ctx, client = _resolve_ctx_client(
                    session_context, ingest_client, surface="@rootsign.trace"
                )
                return await _emit_hitl_action(
                    func=func,
                    args=args,
                    kwargs=kwargs,
                    tool_name=_tool_name,
                    client=client,
                    ctx=ctx,
                    redaction_config=redaction_config,
                    approval_context_builder=approval_context_builder,
                    poll_interval_seconds=poll_interval_seconds,
                    timeout_seconds=timeout_seconds,
                )

            return hitl_wrapper

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            # ADR-012: resolve at invocation, not decoration.
            from rootsign.sdk.facade import _resolve_ctx_client

            ctx, client = _resolve_ctx_client(
                session_context, ingest_client, surface="@rootsign.trace"
            )
            return await _emit_action_record(
                func=func,
                args=args,
                kwargs=kwargs,
                tool_name=_tool_name,
                client=client,
                ctx=ctx,
                redaction_config=redaction_config,
            )

        return wrapper

    return decorator


def _positional_names(func: Callable[..., Any], count: int) -> list[str] | None:
    """Parameter names for the first `count` positional arguments of `func`.

    Extra positionals bound to `*args` take that parameter's name. Returns
    None when the signature cannot be read, so the caller can fail closed.
    """
    import inspect

    try:
        parameters = list(inspect.signature(func).parameters.values())
    except (TypeError, ValueError):
        return None
    names: list[str] = []
    for parameter in parameters:
        if len(names) >= count:
            break
        if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD):
            names.append(parameter.name)
        elif parameter.kind is parameter.VAR_POSITIONAL:
            names.extend([parameter.name] * (count - len(names)))
            break
        else:
            break
    return names


def _redacted_call_input(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    redaction_config: RedactionConfig | None,
) -> dict[str, Any]:
    """The recorded input of one call, `{"args": [...], "kwargs": {...}}`, redacted.

    Redaction rules match field names, and positional arguments have none in
    the recorded payload, so without help `send(email)` would store the
    address in the clear while `send(email=...)` redacts it. Positional values
    are therefore also matched under their parameter names (ADR-006).
    """
    payload: dict[str, Any] = _to_json_safe({"args": list(args), "kwargs": dict(kwargs)})
    if redaction_config is None:
        return payload
    return redaction_config.redact_call(payload, _positional_names(func, len(args)))


async def _emit_action_record(
    *,
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    tool_name: str,
    client: IngestClient,
    ctx: SessionContext,
    redaction_config: RedactionConfig | None,
    _input_payload_override: dict[str, Any] | None = None,
) -> Any:
    """Shared emission logic for both plain and LangGraph paths.

    Runs *func* (sync or async), computes input/output hashes around it, then
    fires the ACTION_RECORD envelope. Best-effort ingest — never raises into
    the caller. If *func* raises, the exception is re-raised AFTER the ingest
    attempt so we still record the failed action.

    `_input_payload_override` (ADR-010): when a caller has already built the
    redacted input payload — the MCP proxy has a ready-made `arguments` dict
    that it `_to_json_safe`'d and redacted itself — it passes that dict here.
    We then use it *directly* as `redacted_input` (no `{"args", "kwargs"}`
    wrapping, no second redaction pass) and hash it as-is. When None (every
    framework/plain caller), input is captured from `(args, kwargs)` and
    redacted exactly as before. Output capture is unaffected either way.

    Raises `SessionClosedError`, before *func* runs, once the session has
    closed; while it closes, the close waits for this call (ADR-016 amendment).
    """
    call = ctx._begin_call(f"tool {tool_name!r}")
    try:
        return await _record_call(
            func=func,
            args=args,
            kwargs=kwargs,
            tool_name=tool_name,
            client=client,
            ctx=ctx,
            redaction_config=redaction_config,
            call=call,
            _input_payload_override=_input_payload_override,
        )
    finally:
        ctx._end_call(call)


async def _record_call(
    *,
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    tool_name: str,
    client: IngestClient,
    ctx: SessionContext,
    redaction_config: RedactionConfig | None,
    call: _Call,
    _input_payload_override: dict[str, Any] | None,
) -> Any:
    """`_emit_action_record` for a call the session has admitted."""
    if _input_payload_override is not None:
        redacted_input: Any = _input_payload_override
    else:
        redacted_input = _redacted_call_input(func, args, kwargs, redaction_config)
    input_hash = compute_payload_hash(redacted_input)
    timestamp = datetime.now(timezone.utc)

    # Consume the pending Decision slot BEFORE the tool runs so a failed
    # tool still records the decision_id on its ACTION_RECORD. Single-slot
    # semantics (ADR-008): if record_decision wasn't called or the slot
    # was already consumed by a concurrent action, this returns None and
    # the payload's decision_id will be null.
    decision_id = await ctx._consume_pending_decision_id()

    result: Any = None
    redacted_output: dict[str, Any] | None = None
    output_hash: str | None = None
    error: BaseException | None = None
    try:
        if asyncio.iscoroutinefunction(func):
            result = await func(*args, **kwargs)
        else:
            maybe = func(*args, **kwargs)
            # A sync callable that returns a coroutine — await it. Covers the
            # LangGraphTracer adapter where _call is sync but its body awaits
            # the original ainvoke.
            result = await maybe if asyncio.iscoroutine(maybe) else maybe
        output_payload = _to_json_safe({"result": result})
        redacted_output = (
            redaction_config.redact(output_payload) if redaction_config else output_payload
        )
        output_hash = compute_payload_hash(redacted_output)
    except BaseException as exc:
        error = exc

    await _try_ingest(
        client=client,
        ctx=ctx,
        tool_name=tool_name,
        input_hash=input_hash,
        output_hash=output_hash,
        redacted_input=redacted_input,
        redacted_output=redacted_output,
        timestamp=timestamp,
        decision_id=decision_id,
        call=call,
    )

    if error is not None:
        raise error
    return result


async def _try_ingest(
    *,
    client: IngestClient,
    ctx: SessionContext,
    tool_name: str,
    input_hash: str,
    output_hash: str | None,
    redacted_input: Any,
    redacted_output: Any,
    timestamp: datetime,
    authorization_status: str = "auto_authorized",
    decision_id: UUID | None = None,
    call: _Call | None = None,
) -> IngestResponse | None:
    """Best-effort ingest — never raises (ADR-002 failure isolation rule).

    Returns the `IngestResponse` (which carries `entity_id` = action_id) on
    success, or None when the ingest failed. The original plain-trace path
    discards the return value; the HiTL path uses `entity_id` to bind the
    HiTLCheckpoint to the inserted row.

    `authorization_status` defaults to 'auto_authorized' so existing call
    sites keep their semantics. The HiTL wrapper passes 'pending' to
    publish the ACTION_RECORD before the human-decision wait.

    `decision_id` populates the ACTION_RECORD payload's `decision_id` field
    (already present on ActionRecordPayload as `UUID | None`). Callers fetch
    it from `ctx._consume_pending_decision_id()` so a Decision recorded just
    before this action carries through. None when Decision capture is off
    or the pending slot is already spent. See ADR-008.

    `call` is the admitted call this record belongs to. The action is
    counted before the write, whatever the store then does with it: SESSION_CLOSE's
    total_actions is the seal's final_sequence, the SDK's own count of the
    actions the session had, which the store must not get to decide. Counting
    only what the store accepted (audit #9) let PostgreSQL, which numbers
    records as it writes them, lose a write with no gap in the chain and a
    seal that agreed. "buffered" counts too (ADR-009 Decision 3). If the
    session closed while the call ran past `ROOTSIGN_SESSION_CLOSE_TIMEOUT`,
    the close counted it as missing and nothing is written: see
    `_lost_to_the_close`.
    """
    if not ctx._count_action(call):
        _lost_to_the_close(client, ctx, tool_name)
        return None
    try:
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "sdk_version": SDK_VERSION,
            "event_type": EventType.ACTION_RECORD.value,
            "event_id": str(uuid4()),
            "emitted_at": datetime.now(timezone.utc).isoformat(),
            "agent_id": str(ctx.agent_id),
            "session_id": str(ctx.session_id),
            "payload": {
                "tool_name": tool_name,
                "input_hash": input_hash,
                "output_hash": output_hash,
                "input_redacted": redacted_input if isinstance(redacted_input, dict) else None,
                "output_redacted": redacted_output if isinstance(redacted_output, dict) else None,
                "timestamp": timestamp.isoformat(),
                "authorization_status": authorization_status,
                "decision_id": str(decision_id) if decision_id else None,
            },
        }
        response = await client.handle(envelope)
        _warn_if_refused(response, f"ACTION_RECORD for tool {tool_name!r}")
        logger.debug(
            "ACTION_RECORD tool=%s status=%s ingest=%s store_seq=%s",
            _log_safe(tool_name),
            authorization_status,
            response.status if response is not None else "failed",
            response.sequence_number if response is not None else None,
        )
        return response
    except RecordPersistenceError:
        # The one exception to the failure-isolation rule (ADR-013 Decision
        # 4a): the record could not be persisted *anywhere*. For a HiTL
        # submission this must reach the caller before the gated tool runs;
        # for telemetry it only gets here under ON_RECORD_LOSS=fail, which is
        # an explicit opt-in to a halted agent. Swallowing either would defeat
        # the setting that exists to prevent it.
        raise
    except Exception as ingest_err:  # noqa: BLE001 — see failure isolation rule
        logger.warning(
            "rootsign ingest failed for tool %s: %s",
            _log_safe(tool_name),
            _log_safe(ingest_err),
        )
        return None


def _lost_to_the_close(client: IngestClient, ctx: SessionContext, tool_name: str) -> None:
    """A call outran its session's close: log it, or raise under ON_RECORD_LOSS=fail.

    The close already counted the call, so the session verifies INCOMPLETE.
    Writing the record now would put it after the seal, where it reads as
    tampering, and every store refuses it (spec §3).
    """
    message = (
        f"session {ctx.session_id} closed while tool {_log_safe(tool_name)!r} was still "
        "running, after waiting ROOTSIGN_SESSION_CLOSE_TIMEOUT for it: its record was "
        "not written, and the session verifies INCOMPLETE"
    )
    inner = getattr(client, "_inner", None)
    mode = getattr(client, "on_record_loss", None) or getattr(inner, "on_record_loss", None)
    if mode is None:
        from rootsign.sdk.facade import _active_settings

        mode = _active_settings().ON_RECORD_LOSS
    if mode == "fail":
        raise RecordPersistenceError(message + " (ROOTSIGN_ON_RECORD_LOSS=fail)")
    logger.warning("rootsign: %s", message)


async def _emit_hitl_action(
    *,
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    tool_name: str,
    client: IngestClient,
    ctx: SessionContext,
    redaction_config: RedactionConfig | None,
    approval_context_builder: Callable[[str, dict[str, Any]], dict] | None,
    poll_interval_seconds: float,
    timeout_seconds: float,
    _input_payload_override: dict[str, Any] | None = None,
) -> Any:
    """HiTL-gated tool execution. Spec §S4-TASK 6.

    Flow:
      1. Hash + redact the input.
      2. Build the `context_presented` dict the operator will see in
         `rootsign approve --list` — caller-supplied builder or default.
      3. Insert an ACTION_RECORD via the IngestClient with
         `authorization_status='pending'` and `output_hash=None`. The
         IngestResponse carries the assigned `action_id` (entity_id).
      4. Wait on `HiTLCheckpoint` bound to that action_id +
         action_timestamp. Uses `AsyncSessionLocal` as the per-cycle
         session factory so the loop is isolated from the caller's
         session.
      5. On `HiTLRejectedError` / `HiTLTimeoutError`: propagate. The
         tool is NEVER executed in those paths — that's the whole point
         of the gate.
      6. On approval: run the tool synchronously and return its result.

    What this does NOT do (v0.1.0 limitation, documented in ADR-007):
      * The output is returned to the caller but NOT written back into
        the Action row's `output_hash` / `output_redacted` columns —
        those stay NULL for HiTL actions. The hash chain is computed at
        insert time and stays valid; updating output post-hoc would
        invalidate `self_hash`. Output capture for HiTL is a Phase 2 RPC.
      * The wrapper does NOT emit a follow-up APPROVAL_RECORD envelope.
        The CLI's direct DB write (via `create_with_chain_link`) is the
        single source of truth. Re-emitting would hit the
        `ActionAlreadyResolvedError` guard and log a noisy warning for
        no semantic gain.

    Raises `SessionClosedError`, before anything is recorded, once the session
    has closed; while it closes, the close waits for this call, held or not
    (ADR-016 amendment).
    """
    call = ctx._begin_call(f"tool {tool_name!r}")
    try:
        return await _record_held_call(
            func=func,
            args=args,
            kwargs=kwargs,
            tool_name=tool_name,
            client=client,
            ctx=ctx,
            redaction_config=redaction_config,
            approval_context_builder=approval_context_builder,
            poll_interval_seconds=poll_interval_seconds,
            timeout_seconds=timeout_seconds,
            call=call,
            _input_payload_override=_input_payload_override,
        )
    finally:
        ctx._end_call(call)


async def _record_held_call(
    *,
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    tool_name: str,
    client: IngestClient,
    ctx: SessionContext,
    redaction_config: RedactionConfig | None,
    approval_context_builder: Callable[[str, dict[str, Any]], dict] | None,
    poll_interval_seconds: float,
    timeout_seconds: float,
    call: _Call,
    _input_payload_override: dict[str, Any] | None,
) -> Any:
    """`_emit_hitl_action` for a call the session has admitted."""
    # Backend dispatch (ADR-011 §6): the JSONL backend has no shared store for
    # the async poll loop, so it uses a synchronous inline TTY prompt. Detect
    # BEFORE importing the DB stack (which lives in the optional postgres extra).
    if _is_jsonl_backend(client):
        return await _emit_hitl_action_sync(
            func=func,
            args=args,
            kwargs=kwargs,
            tool_name=tool_name,
            client=client,
            ctx=ctx,
            redaction_config=redaction_config,
            approval_context_builder=approval_context_builder,
            call=call,
            _input_payload_override=_input_payload_override,
        )

    # The cloud transport has no approval flow until the hosted backend is
    # live. Refuse before sending the pending action: the PostgreSQL poll loop
    # below would otherwise poll a local database nobody configured.
    if _is_cloud_backend(client):
        from rootsign.errors import HiTLUnsupportedBackendError

        raise HiTLUnsupportedBackendError(tool_name, backend="cloud")
    # A LocalIngestClient writes into the caller's transaction, which is not
    # committed while the call waits: nobody could see the pending record to
    # approve it, and the hold ended in a misleading ActionNotFoundError.
    if _is_caller_transaction(client):
        from rootsign.errors import HiTLUnsupportedBackendError

        raise HiTLUnsupportedBackendError(tool_name, backend="transaction")

    # Lazy imports — HiTL is a Sprint 4 surface and pulling these at
    # module load would pessimize cold start for non-HiTL users.
    with postgres_extra_required():
        from rootsign.database import AsyncSessionLocal
        from rootsign.sdk.hitl import HiTLCheckpoint

    # 1. Hash + redact input. `_to_json_safe` defangs non-JSON values
    #    (LangChain BaseMessage, dataclasses, arbitrary objects) BEFORE they
    #    reach redaction, the payload hash, and the input_redacted JSONB column
    #    — mirroring _emit_action_record. Without it a non-JSON-safe arg throws
    #    on JSONB insert, which in the HiTL path escalates to a RuntimeError
    #    (the pending ACTION_RECORD must succeed for the gate to proceed), and
    #    desyncs input_hash from the stored payload (breaks verify-time binding).
    # `_input_payload_override` (ADR-010): the MCP proxy supplies an
    # already-safe, already-redacted `arguments` dict, so we use it directly
    # and keep the HiTL path's stored input_redacted shape identical to the
    # auto path's. Otherwise capture from (args, kwargs) as before.
    if _input_payload_override is not None:
        redacted_input: Any = _input_payload_override
    else:
        redacted_input = _redacted_call_input(func, args, kwargs, redaction_config)
    input_hash = compute_payload_hash(redacted_input)
    timestamp = datetime.now(timezone.utc)

    # 2. Build context_presented from the REDACTED input — never the raw
    #    payload. The HiTL CLI / poll loop persists this dict to
    #    `approvals.context_presented`, so raw PII landing here would
    #    survive in the audit table indefinitely. Audit fix.
    if approval_context_builder is not None:
        context_presented = approval_context_builder(tool_name, redacted_input)
    else:
        # Cap the summary at 500 chars so a multi-MB JSON payload doesn't
        # become unreadable in the CLI listing. Operators wanting the
        # full payload can fetch input_redacted directly.
        context_presented = {
            "tool_name": tool_name,
            "input_summary": str(redacted_input)[:500],
        }

    # 3. Submit pending ACTION_RECORD — must succeed; HiTL cannot proceed
    #    without a row to poll on. Unlike the auto_authorized path which
    #    treats ingest as best-effort, here a failed envelope means there
    #    is no DB row to vote on, so the wait would deadlock for
    #    `timeout_seconds`. Raise immediately so the caller can retry or
    #    fall back to auto-authorized.
    #
    # Consume the pending Decision slot before submitting so the pending
    # ACTION_RECORD carries decision_id to its eventual approved/rejected
    # outcome. Single-slot semantics per ADR-008 — same contract as the
    # auto-authorized path.
    decision_id = await ctx._consume_pending_decision_id()
    response = await _try_ingest(
        client=client,
        ctx=ctx,
        tool_name=tool_name,
        input_hash=input_hash,
        output_hash=None,
        redacted_input=redacted_input,
        redacted_output=None,
        timestamp=timestamp,
        authorization_status="pending",
        decision_id=decision_id,
        call=call,
    )
    if response is None or response.entity_id is None:
        # A RootSignError, so `except RootSignError` catches it on every
        # backend; the cloud transport raises the same class for this case.
        raise HiTLPersistenceError(_PENDING_NOT_STORED, tool_name=tool_name)
    action_id = response.entity_id

    # 4. Wait for resolution. The checkpoint opens its own session per
    #    poll cycle from AsyncSessionLocal — not the caller's session.
    checkpoint = HiTLCheckpoint(
        action_id=action_id,
        action_timestamp=timestamp,
        session_factory=AsyncSessionLocal,
        poll_interval_seconds=poll_interval_seconds,
        timeout_seconds=timeout_seconds,
    )
    # 5. HiTLRejectedError / HiTLTimeoutError propagate out. The CLI has
    #    already written the corresponding APPROVAL_RECORD (or the
    #    checkpoint's _record_timeout did) so the audit trail is complete.
    await checkpoint.wait_for_approval(context_presented=context_presented)

    # 6. Approved — execute the tool and return the result.
    if asyncio.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    maybe = func(*args, **kwargs)
    return await maybe if asyncio.iscoroutine(maybe) else maybe


def _is_jsonl_backend(client: IngestClient) -> bool:
    """True if *client* is (or wraps, e.g. BufferedIngestClient) a JSONL client.

    jsonl_client is a core (DB-free) module, so importing it here is cheap and
    keeps the guard-rail clean.
    """
    from rootsign.sdk.jsonl_client import JsonlIngestClient

    inner = getattr(client, "_inner", None)
    return isinstance(client, JsonlIngestClient) or isinstance(inner, JsonlIngestClient)


def _is_caller_transaction(client: IngestClient) -> bool:
    """True if *client* is (or wraps) a LocalIngestClient on the caller's session."""
    from rootsign.sdk.client import LocalIngestClient

    inner = getattr(client, "_inner", None)
    return isinstance(client, LocalIngestClient) or isinstance(inner, LocalIngestClient)


def _is_cloud_backend(client: IngestClient) -> bool:
    """True if *client* is (or wraps) the cloud transport, `HttpIngestClient`."""
    from rootsign.sdk.client import HttpIngestClient

    inner = getattr(client, "_inner", None)
    return isinstance(client, HttpIngestClient) or isinstance(inner, HttpIngestClient)


#: First words the inline approval prompt accepts as "approve". Anything else,
#: including an empty answer, rejects: the prompt's default is No.
_APPROVE_WORDS = frozenset({"y", "yes", "a", "approve", "approved"})


def _parse_approval_answer(raw: str) -> tuple[bool, str | None]:
    """Split an inline approval answer into (approved, note).

    The first word decides; the rest of the line is the note recorded in the
    APPROVAL_RECORD. This used to read only the first character and keep the
    rest as the note, so typing "yes" approved with the note "es", and "no"
    rejected with the note "o", both written into the audit trail.
    """
    first, _, rest = raw.strip().partition(" ")
    approved = first.lower().rstrip(",.:;!") in _APPROVE_WORDS
    return approved, rest.strip() or None


async def _emit_hitl_action_sync(
    *,
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    tool_name: str,
    client: IngestClient,
    ctx: SessionContext,
    redaction_config: RedactionConfig | None,
    approval_context_builder: Callable[[str, dict[str, Any]], dict] | None,
    call: _Call | None = None,
    _input_payload_override: dict[str, Any] | None = None,
) -> Any:
    """Synchronous HiTL for the JSONL backend (ADR-011 §6).

    Fail-fast (before any tool work) when there is no TTY — a headless
    `require_approval=True` run on JSONL can't prompt and has no shared store to
    poll, so it raises `HiTLUnsupportedBackendError`. With a TTY: insert the
    pending ACTION_RECORD, prompt inline (via `asyncio.to_thread(input, …)` so
    the event loop never blocks), write the APPROVAL_RECORD, then run the tool
    on approval or raise `HiTLRejectedError` on rejection.
    """
    import getpass
    import sys

    from rootsign.errors import HiTLRejectedError, HiTLUnsupportedBackendError

    # Fail-fast on first invocation, before any work, if we can't prompt.
    if not sys.stdin.isatty():
        raise HiTLUnsupportedBackendError(tool_name)

    if _input_payload_override is not None:
        redacted_input: Any = _input_payload_override
    else:
        redacted_input = _redacted_call_input(func, args, kwargs, redaction_config)
    input_hash = compute_payload_hash(redacted_input)
    timestamp = datetime.now(timezone.utc)

    if approval_context_builder is not None:
        context_presented = approval_context_builder(tool_name, redacted_input)
    else:
        context_presented = {"tool_name": tool_name, "input_summary": str(redacted_input)[:500]}

    # Insert the pending ACTION_RECORD so the chain carries the row (mirrors the
    # postgres path). Must succeed — no row means nothing to approve against.
    decision_id = await ctx._consume_pending_decision_id()
    response = await _try_ingest(
        client=client,
        ctx=ctx,
        tool_name=tool_name,
        input_hash=input_hash,
        output_hash=None,
        redacted_input=redacted_input,
        redacted_output=None,
        timestamp=timestamp,
        authorization_status="pending",
        decision_id=decision_id,
        call=call,
    )
    if response is None or response.entity_id is None:
        raise HiTLPersistenceError(_PENDING_NOT_STORED, tool_name=tool_name)
    action_id = response.entity_id

    prompt = f"[rootsign] Approve tool {tool_name!r}? [y/N] (text after y/n is a note): "
    raw = (await asyncio.to_thread(input, prompt)).strip()
    approved, note = _parse_approval_answer(raw)

    await _emit_approval_record(
        client=client,
        ctx=ctx,
        action_id=action_id,
        action_timestamp=timestamp,
        approver_id=f"tty:{getpass.getuser()}",
        approver_type="human",
        context_presented=context_presented,
        decision="approved" if approved else "rejected",
        decision_reason=note,
        required=True,
        tool_name=tool_name,
    )

    if not approved:
        raise HiTLRejectedError(action_id, reason=note or "rejected at prompt")

    if asyncio.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    maybe = func(*args, **kwargs)
    return await maybe if asyncio.iscoroutine(maybe) else maybe


# Called by the JSONL inline prompt (_emit_hitl_action_sync, above) with
# required=True. The PostgreSQL HiTL path (`rootsign approve`, the poll loop)
# writes APPROVAL_RECORD rows directly via
# CRUDApproval.create_with_chain_link instead; see _emit_hitl_action. Also the
# hook Phase 2's HttpIngestClient will use.
async def _emit_approval_record(
    *,
    client: IngestClient,
    ctx: SessionContext,
    action_id: UUID,
    action_timestamp: datetime,  # noqa: ARG001 — see comment below
    approver_id: str,
    approver_type: str,
    context_presented: dict,
    decision: str,
    decision_reason: str | None = None,
    parent_approval_id: UUID | None = None,
    response_latency_ms: int | None = None,
    required: bool = False,
    tool_name: str | None = None,
) -> None:
    """Emit an APPROVAL_RECORD via the IngestClient.

    `required=True` is for a caller that is about to act on the decision, as
    the JSONL inline prompt is: if the record is not stored, raise
    `HiTLPersistenceError` (naming `tool_name`) so the held tool never runs.
    An approval record is the authorization control, not telemetry; the
    JSONL prompt used to log the failure and run the approved tool anyway.

    Sibling of `_emit_action_record`. Two intentional differences:

    * **No sequence number.** APPROVAL_RECORD is not part of the hash
      chain (Sprint 4 Flag 4). The Action chain stays gap-free regardless
      of whether/how long the human took, so verify_chain still returns
      VALID on sessions that contain pending or timed-out actions.

    * **`action_timestamp` is accepted but not serialized.** Callers (the
      `rootsign approve` CLI and `HiTLCheckpoint`) carry it forward for
      hypertable-safe DB lookups via `CRUDApproval.create_with_chain_link`.
      Including it on this helper's signature keeps both code paths
      (envelope emit and direct CRUD insert) symmetrical so we can later
      add it to `ApprovalRecordPayload` without changing call sites.

    Failure-isolation rule (ADR-002): an ingest failure here is logged at
    WARNING and swallowed. The HiTL contract is enforced by the DB write
    in `CRUDApproval.create_with_chain_link`; the envelope is for the
    cloud backend's eventual-consistency view and must never block the
    decorated tool from returning. Keyword-only signature throughout
    (Sprint 4 Flag 1).
    """
    try:
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "sdk_version": SDK_VERSION,
            "event_type": EventType.APPROVAL_RECORD.value,
            "event_id": str(uuid4()),
            "emitted_at": datetime.now(timezone.utc).isoformat(),
            "agent_id": str(ctx.agent_id),
            "session_id": str(ctx.session_id),
            "payload": {
                "action_id": str(action_id),
                "approver_id": approver_id,
                "approver_type": approver_type,
                "context_presented": context_presented,
                "decision": decision,
                "decision_reason": decision_reason,
                "parent_approval_id": (str(parent_approval_id) if parent_approval_id else None),
                "response_latency_ms": response_latency_ms,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        response = await client.handle(envelope)
        if not required:
            _warn_if_refused(response, f"APPROVAL_RECORD for tool {tool_name!r}")
        if required and getattr(response, "status", None) != "accepted":
            raise HiTLPersistenceError(
                "the approval record was refused "
                f"({getattr(response, 'error_code', None)}: "
                f"{getattr(response, 'error_message', None)})",
                tool_name=tool_name,
            )
        logger.debug(
            "APPROVAL_RECORD emitted action_id=%s decision=%s approver_type=%s",
            action_id,
            decision,
            approver_type,
        )
    except RecordPersistenceError:
        # The one exception to the failure-isolation rule (ADR-013 Decision
        # 4a): the record could not be persisted *anywhere*. For a HiTL
        # submission this must reach the caller before the gated tool runs;
        # for telemetry it only gets here under ON_RECORD_LOSS=fail, which is
        # an explicit opt-in to a halted agent. Swallowing either would defeat
        # the setting that exists to prevent it.
        raise
    except Exception as ingest_err:  # noqa: BLE001 — see failure isolation rule
        if required:
            raise HiTLPersistenceError(
                f"the approval record was not written ({type(ingest_err).__name__}: {ingest_err})",
                tool_name=tool_name,
            ) from ingest_err
        logger.warning(
            "rootsign: _emit_approval_record failed for action_id=%s: %s",
            action_id,
            ingest_err,
        )


def _decision_problem(payload: dict[str, Any]) -> str | None:
    """Why a store would refuse this decision payload, or None if it is valid.

    Checked in the SDK with the schema PostgreSQL validates against, so a bad
    value is refused the same way on every backend. The JSONL backend used to
    store whatever it was given: `confidence=1.5` was recorded there and
    refused by PostgreSQL.
    """
    try:
        DecisionRecordPayload.model_validate(payload)
    except ValidationError as exc:
        return "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
    return None


async def _emit_decision_record(
    *,
    client: IngestClient,
    ctx: SessionContext,
    selected_action: str,
    reasoning_summary: str | None = None,
    confidence: float | None = None,
    alternatives_considered: list[str] | None = None,
) -> UUID | None:
    """Emit a DECISION_RECORD envelope and return the handler-assigned id.

    Called by `SessionContext.record_decision` after the CAPTURE_DECISIONS
    gate. Honors `ROOTSIGN_REASONING_DEPTH`:

    * MINIMAL — `reasoning_summary` dropped; `alternatives_considered` dropped.
    * SUMMARY — `reasoning_summary` truncated to 500 chars; alternatives dropped.
    * FULL    — `reasoning_summary` truncated to 10,000 chars; alternatives kept.

    The actual depth used is recorded on the payload's `reasoning_depth`
    field so a replay consumer can tell whether `reasoning_summary` is
    `None` because the developer didn't supply one or because MINIMAL
    dropped it (ADR-008).

    Wire-format detail: the envelope does NOT include `decision_id`.
    `DecisionRecordPayload` is `extra='forbid'` and the handler assigns
    the id itself, returning it in `IngestResponse.entity_id`. This helper
    reads it back and returns it so the caller can stash it in
    `_pending_decision_id`.

    Failure isolation (ADR-002): any ingest failure is logged at WARNING
    and the helper returns `None` instead of raising. The caller treats
    `None` as "Decision was not captured" — the auto-authorized path
    continues and the next Action gets a null `decision_id`.

    Keyword-only signature (Sprint 4 Flag 1).
    """
    # Read like every other setting: from init() if it ran, else now.
    from rootsign.sdk.config import ReasoningDepth
    from rootsign.sdk.facade import _active_settings

    depth = _active_settings().REASONING_DEPTH
    if depth == ReasoningDepth.MINIMAL:
        summary: str | None = None
        alts: list[str] = []
    else:
        max_chars = 500 if depth == ReasoningDepth.SUMMARY else 10_000
        summary = reasoning_summary[:max_chars] if reasoning_summary else None
        alts = list(alternatives_considered or []) if depth == ReasoningDepth.FULL else []

    try:
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "sdk_version": SDK_VERSION,
            "event_type": EventType.DECISION_RECORD.value,
            "event_id": str(uuid4()),
            "emitted_at": datetime.now(timezone.utc).isoformat(),
            "agent_id": str(ctx.agent_id),
            "session_id": str(ctx.session_id),
            "payload": {
                "selected_action": selected_action,
                "reasoning_summary": summary,
                "confidence": confidence,
                "alternatives_considered": alts,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "reasoning_depth": depth.value,
                "reasoning_captured": summary is not None,
            },
        }
        problem = _decision_problem(envelope["payload"])
        if problem is not None:
            logger.warning(
                "rootsign: decision not recorded (%s); the next action is not linked to one",
                _log_safe(problem),
            )
            return None
        response = await client.handle(envelope)
        if response is None or response.entity_id is None:
            logger.warning(
                "rootsign: _emit_decision_record got no entity_id "
                "(response=%s); pending slot will not be set",
                response,
            )
            return None
        logger.debug(
            "DECISION_RECORD emitted decision_id=%s selected_action=%s depth=%s",
            response.entity_id,
            selected_action,
            depth.value,
        )
        return response.entity_id
    except RecordPersistenceError:
        # The one exception to the failure-isolation rule (ADR-013 Decision
        # 4a): the record could not be persisted *anywhere*. For a HiTL
        # submission this must reach the caller before the gated tool runs;
        # for telemetry it only gets here under ON_RECORD_LOSS=fail, which is
        # an explicit opt-in to a halted agent. Swallowing either would defeat
        # the setting that exists to prevent it.
        raise
    except Exception as ingest_err:  # noqa: BLE001 — see failure isolation rule
        logger.warning(
            "rootsign: _emit_decision_record failed for selected_action=%s: %s",
            selected_action,
            ingest_err,
        )
        return None
