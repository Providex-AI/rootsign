"""RootSign error hierarchy.

Two layers live here:

* Ingest-side errors (`IngestError` and subclasses) are raised by the CRUD
  layer when an ingest-side invariant fails, then caught by
  `IngestHandler.handle()` which maps them to an `error_code` in the
  `IngestResponse`. Adding a new subclass means adding a new code to the
  registry in the Ingestion Spec, Section 5.3.

* HiTL / SDK errors (`HiTLTimeoutError`, `HiTLRejectedError`,
  `EscalationDepthExceededError`) propagate out of `@rootsign.trace(
  require_approval=True)` to the application code. They are NOT ingest
  rejections — they're synchronous failures of the human-in-the-loop
  contract that the caller is expected to handle.

Both layers share the `RootSignError` root so `except RootSignError` is the
single catch-all when something rootsign-shaped goes wrong.

Living in rootsign/ root (rather than rootsign/ingest/ or rootsign/sdk/)
keeps the dependency direction clean — crud, sdk, and ingest can all
import from here without back-edges.
"""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from uuid import UUID


class RootSignError(Exception):
    """Top of the rootsign error hierarchy.

    Every exception rootsign raises out of public surfaces (CRUD, SDK
    decorators, CLIs) is a subclass of this. Application code that wants
    the broadest possible catch-all can use:

        try:
            await tool.ainvoke(...)
        except RootSignError:
            ...
    """


class IngestError(RootSignError):
    """Base class for all ingest-side, application-level rejections.

    Subclasses set `error_code` and `retryable` as class attributes so the
    handler can translate uniformly:

        except IngestError as e:
            return rejected(error_code=e.error_code,
                            error_message=str(e),
                            retryable=e.retryable)
    """

    error_code: str = "INTERNAL_ERROR"
    retryable: bool = True


class UnknownAgentError(IngestError):
    error_code = "UNKNOWN_AGENT"
    retryable = False


class SessionNotFoundError(IngestError):
    error_code = "SESSION_NOT_FOUND"
    retryable = False


class SessionClosedError(IngestError):
    error_code = "SESSION_CLOSED"
    retryable = False


class SessionAlreadyExistsError(IngestError):
    error_code = "SESSION_ALREADY_EXISTS"
    retryable = False


class ActionNotFoundError(IngestError):
    error_code = "ACTION_NOT_FOUND"
    retryable = False


class ActionAlreadyResolvedError(IngestError):
    """The target Action is in a terminal authorization_status — no further
    APPROVAL_RECORDs (regardless of decision) may modify it."""

    error_code = "ACTION_ALREADY_RESOLVED"
    retryable = False


class ApprovalParentNotFoundError(IngestError):
    """parent_approval_id supplied but no matching Approval row exists for the
    same action_id."""

    error_code = "APPROVAL_PARENT_NOT_FOUND"
    retryable = False


class IngestValidationError(IngestError):
    """Payload validation failure that isn't covered by a more specific code
    (e.g. an `escalated` decision arriving with parent_approval_id set —
    Phase 0 enforces 2-level escalation only)."""

    error_code = "VALIDATION_ERROR"
    retryable = False


class HashChainBrokenError(IngestError):
    error_code = "HASH_CHAIN_BROKEN"
    retryable = False


# ---------------------------------------------------------------------------
# HiTL checkpoint errors (Sprint 4)
#
# These are raised out of @rootsign.trace(require_approval=True) into the
# caller's frame. They are not IngestError subclasses because they do not
# represent ingest rejections — the ACTION_RECORD / APPROVAL_RECORD writes
# succeed; what failed is the human-in-the-loop contract.
# ---------------------------------------------------------------------------


class HiTLTimeoutError(RootSignError):
    """The HiTL poll loop timed out before a human responded.

    By the time this is raised, the SDK has already written:
      * an APPROVAL_RECORD with approver_type='timeout_auto_rejected'
      * Action.authorization_status='timed_out' (terminal)

    The forensic distinction between "a human said no" (human_rejected) and
    "nobody responded" (timed_out) is preserved by these two records.
    """

    def __init__(self, action_id: UUID, timeout_seconds: int | float):
        super().__init__(
            f"HiTL approval timed out after {int(timeout_seconds)}s for "
            f"action {action_id}. Status set to timed_out."
        )
        self.action_id = action_id
        self.timeout_seconds = timeout_seconds


class HiTLRejectedError(RootSignError):
    """A human explicitly rejected the pending action via `rootsign approve --reject`.

    By the time this is raised, the SDK has already written:
      * an APPROVAL_RECORD with decision='rejected'
      * Action.authorization_status='human_rejected' (terminal)
    """

    def __init__(self, action_id: UUID, reason: str | None = None):
        msg = f"Action {action_id} rejected by approver."
        if reason:
            msg += f" Reason: {reason}"
        super().__init__(msg)
        self.action_id = action_id
        self.reason = reason


class EscalationDepthExceededError(RootSignError):
    """A chained escalation arrived where Phase 0 / Phase 1 only allows
    2-level escalation. Reserved for use by the trace decorator's escalation
    handling — CRUDApproval still raises IngestValidationError for the
    ingest-path equivalent because the Ingestion Spec already pins that
    error_code."""

    def __init__(self, action_id: UUID):
        super().__init__(f"Escalation depth limit (1) exceeded for action {action_id}")
        self.action_id = action_id


class RecordPersistenceError(RootSignError):
    """A record could not be persisted: a write that failed on JSONL or PostgreSQL,
    or, on the cloud transport, the wire down *and* the spool unwritable.

    The bottom rung of ADR-013 Decision 4a's ladder. Telemetry does **not**
    raise this by default: ADR-002's isolation rule holds, the record drops
    with accounting (a log line, and a gap in the chain or, on PostgreSQL, a
    seal that counts more actions than the store holds), and the agent keeps
    running. Setting ``ROOTSIGN_ON_RECORD_LOSS=fail`` opts the telemetry path
    into raising it instead — for deployments whose auditor prefers a halted
    agent to an incomplete record.

    Its HiTL subclass is *always* raised, regardless of that setting. So is
    this class when `rootsign.session()` cannot open a session at all (the
    agent cannot be registered or SESSION_OPEN cannot be written): a session
    that never opened leaves no evidence of what was missed, so it fails
    closed before the body runs.
    """


class HiTLPersistenceError(RecordPersistenceError):
    """A human-in-the-loop control record could not be durably persisted.

    Raised **before** the gated tool executes, exactly as a rejection would be.
    An Approval record is not observability — it *is* the authorization
    control, and a control whose record can be lost is not a control. So this
    is the one place the failure-isolation rule yields: an ungoverned action is
    worse than a failed one.

    Covers both halves of the HiTL write: the pending ACTION_RECORD that the
    approval will be voted on, and the APPROVAL_RECORD itself.
    """

    def __init__(self, detail: str, *, tool_name: str | None = None):
        prefix = f"HiTL record for tool {tool_name!r} " if tool_name else "HiTL record "
        super().__init__(
            prefix + f"could not be persisted: {detail}. The gated action was not executed."
        )
        self.tool_name = tool_name


class RootSignPostgresExtraRequired(RootSignError):
    """The Postgres backend was requested but the DB stack isn't installed.

    Since ADR-011, the SQLAlchemy / asyncpg / alembic stack lives in the
    optional ``postgres`` extra so ``pip install rootsign`` stays dependency-
    light and DB-free (the default backend is JSONL). Selecting
    ``ROOTSIGN_BACKEND=postgres`` (or the deprecated ``local``) without that
    extra raises this — with the exact install command — instead of a bare
    ``ModuleNotFoundError`` deep in the import graph.
    """

    INSTALL_HINT = (
        "ROOTSIGN_BACKEND=postgres requires the database extra. Install with:  "
        "pip install 'rootsign[postgres]'"
    )

    def __init__(self, detail: str | None = None):
        message = self.INSTALL_HINT if detail is None else f"{self.INSTALL_HINT}  ({detail})"
        super().__init__(message)


@contextmanager
def postgres_extra_required() -> "Iterator[None]":
    """Translate a missing DB stack into `RootSignPostgresExtraRequired`.

    Wrap the lazy imports of any code path that needs Postgres::

        with postgres_extra_required():
            from sqlalchemy import select

            from rootsign.database import AsyncSessionLocal

    Since ADR-011 those imports are deferred into function bodies so the core
    install stays DB-free. Deferring alone only moves *where* the failure
    happens, though — without this, a user on `pip install rootsign` who calls
    a DB-backed path gets `ModuleNotFoundError: No module named 'sqlalchemy'`
    from somewhere deep in the import graph, with no hint that an extra exists.
    `get_ingest_client` already translated; several SDK entry points did not,
    so the same mistake produced a helpful message or a bare traceback
    depending on which door you came through.

    Only wrap the imports themselves. A `ModuleNotFoundError` from unrelated
    application code inside the block would be mislabelled as a missing extra.
    """
    try:
        yield
    except ModuleNotFoundError as exc:
        raise RootSignPostgresExtraRequired(f"missing module: {exc.name}") from exc


class RootSignCloudExtraRequired(RootSignError):
    """The cloud backend was requested but the HTTP stack isn't installed.

    Mirrors `RootSignPostgresExtraRequired` (ADR-011 Decision 7): the
    `httpx` dependency lives in the optional ``cloud`` extra (ADR-013
    Decision 2) so ``pip install rootsign`` stays at four dependencies.
    Selecting ``ROOTSIGN_BACKEND=cloud`` — or running ``rootsign-admin sync``
    — without that extra raises this, with the exact install command, instead
    of a bare ``ModuleNotFoundError`` from inside the transport.
    """

    INSTALL_HINT = (
        "ROOTSIGN_BACKEND=cloud requires the cloud extra. Install with:  "
        "pip install 'rootsign[cloud]'"
    )

    def __init__(self, detail: str | None = None):
        message = self.INSTALL_HINT if detail is None else f"{self.INSTALL_HINT}  ({detail})"
        super().__init__(message)


@contextmanager
def cloud_extra_required() -> "Iterator[None]":
    """Translate a missing `httpx` into `RootSignCloudExtraRequired`.

    Same shape and same reason as `postgres_extra_required` — wrap only the
    lazy import itself, never surrounding application code, or an unrelated
    `ModuleNotFoundError` gets mislabelled as a missing extra::

        with cloud_extra_required():
            import httpx
    """
    try:
        yield
    except ModuleNotFoundError as exc:
        raise RootSignCloudExtraRequired(f"missing module: {exc.name}") from exc


class HiTLUnsupportedBackendError(RootSignError):
    """`require_approval=True` used with a backend that can't support it here.

    The JSONL backend (ADR-011) offers *synchronous* HiTL only — an inline TTY
    prompt (PRD 1.4). It has no shared store for the async poll loop / the
    cross-process `rootsign approve` CLI. So a headless run (no TTY) with
    `require_approval=True` on the JSONL backend raises this on the tool's first
    invocation, before any work runs — with the fix in the message.

    The cloud transport raises it too (`backend="cloud"`): its approvals will
    come from the hosted backend, which is not live yet, and the PostgreSQL
    poll loop it used to fall through to polled a local database a cloud user
    never configured.

    So does a `LocalIngestClient` bound to the caller's own transaction
    (`backend="transaction"`): its pending record is not committed until the
    caller commits, so nobody can approve it while the call waits.
    """

    FIX_HINT = (
        "Human-in-the-loop with require_approval=True needs either an interactive "
        "terminal (JSONL backend prompts inline) or the shared store: set "
        "ROOTSIGN_BACKEND=postgres for the async poll-loop / `rootsign approve` flow."
    )

    CLOUD_HINT = (
        "Approvals on the cloud transport will come from the hosted backend, which is "
        "not live yet. Set ROOTSIGN_BACKEND=postgres to approve with `rootsign approve`, "
        "or use the JSONL backend in an interactive terminal."
    )

    TRANSACTION_HINT = (
        "A held call's pending record must be committed when it is written, so that "
        "`rootsign approve` can see it. Use ManagedLocalIngestClient, which commits each "
        "record (rootsign.init() uses it), instead of LocalIngestClient(db=...)."
    )

    def __init__(self, tool_name: str | None = None, *, backend: str | None = None):
        where, hint = {
            "cloud": ("on the cloud transport", self.CLOUD_HINT),
            "transaction": ("with a client bound to your own transaction", self.TRANSACTION_HINT),
        }.get(backend or "", ("on this backend", self.FIX_HINT))
        prefix = f"HiTL not available for tool {tool_name!r} {where}. " if tool_name else ""
        super().__init__(prefix + hint)
        self.tool_name = tool_name


class RootSignNotInitializedError(RootSignError):
    """A tracer needed a session context and found none (ADR-012).

    Raised when `wrap_tools` / `@rootsign.trace` / the MCP proxy / decision
    capture are used without explicit `ctx=`/`client=` *and* outside an
    `async with rootsign.session(...)` block — i.e. the ContextVar is unset.
    The message carries the two-line fix because this is, by construction, a
    first-run error.
    """

    FIX_HINT = (
        "No rootsign session is active. Either open one:\n"
        '    rootsign.init(agent="my-agent")\n'
        '    async with rootsign.session(objective="..."):  # then wrap/trace inside\n'
        "or pass the context explicitly: ctx=<SessionContext>, client=<IngestClient>."
    )

    def __init__(self, surface: str | None = None):
        prefix = f"{surface} requires a session context. " if surface else ""
        super().__init__(prefix + self.FIX_HINT)
        self.surface = surface
