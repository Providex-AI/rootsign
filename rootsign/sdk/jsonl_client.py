"""JsonlIngestClient — append-only JSONL local backend (ADR-011).

The zero-dependency default: `pip install rootsign` writes a tamper-evident
hash chain to `$ROOTSIGN_DATA_DIR/sessions/<session_id>.jsonl` with no Docker,
no Postgres, no migrations. Implements the `IngestClient` ABC (ADR-002), so it
is a drop-in at every call site — including as the inner of
`BufferedIngestClient` (ADR-009).

**Client-side chain compute (ADR-011 Decision 3).** In Postgres mode the store
assigns `sequence_number` / `prev_action_hash` and computes `self_hash` under a
row lock. There is no store here, so the chain is advanced in memory per
session by the shared `rootsign.chain_state.ChainRegistry` — the same helper
the cloud transport uses (ADR-013 Decision 1), so there is one client-side
sealer rather than one per backend, and one place that mints `action_id`.
`self_hash` still comes from the **frozen canonical formula**
(`rootsign.hashing.compute_action_self_hash`, ADR-001); the cross-backend
contract test pins byte-identical results across all three backends.

A payload that arrives **already sealed** keeps its seal (see
`ChainState.seal`): that is how a spooled cloud envelope lands in a session
file under the identity it was sealed with, instead of being re-minted into a
chain that never existed.

**Record shape.** ACTION_RECORD lines are written *flat* — the eight canonical
fields at the top level — so `verify_session_local` can recompute the hash
directly (that is also the legacy store-export shape). All five event types are
appended, so a session file is a complete replay artifact; `verify` filters to
ACTION_RECORD lines when rebuilding the chain.

**The session seal (ADR-016).** When a session this client opened closes, the
close line carries a seal computed by `rootsign.seal` from the lines this
client wrote for it: the chain's length and tail, the open fields, and a
digest of the decisions, approvals and action statuses. A close that arrives
already sealed (a spooled cloud close, sealed by the transport over the whole
session) keeps that seal, as a spooled action keeps its chain fields. A close
for a session this client never saw open is written unsealed: sealing part of
a session would vouch for records it never held. As the cloud transport's
spool (`seal_sessions=False`) it never seals: the transport does.

**Nothing after the close.** A record for a session this client has closed is
refused with `SESSION_CLOSED` (spec §3, as PostgreSQL refuses it) and never
written: a line after the seal would make an honest session verify TAMPERED.

**Durability (Decision 4).** `O_APPEND`, one JSON object per line, `fsync` per
`ROOTSIGN_JSONL_FSYNC` (`chain` = after ACTION/APPROVAL records and the sealed
SESSION_CLOSE, the default; `always`; `never`). Single-writer-per-session-file is the documented contract —
an in-process `asyncio.Lock` serializes sequence assignment and file writes;
there is no cross-process file locking (that's the graduation to `postgres`).
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

import json

from rootsign.chain_state import ChainRegistry, new_record_id
from rootsign.seal import ACTION_SEAL_FIELDS, compute_seal, jsonl_session_facts, total_actions
from rootsign.ingest.idempotency import IdempotencyStore
from rootsign.ingest.schemas import ErrorCode, EventType, IngestResponse
from rootsign.sdk.client import IngestClient, _FailsOnRecordLoss
from rootsign.sdk._file_io import write_all

logger = logging.getLogger("rootsign.sdk.jsonl_client")

DEFAULT_DATA_DIR = "~/.rootsign"
_FSYNC_MODES = ("chain", "always", "never")
# Event types whose durability we guarantee under the default `chain` policy —
# they carry the tamper-evidence (the chain, its approvals, and the seal).
_CHAIN_CRITICAL = {
    EventType.ACTION_RECORD.value,
    EventType.APPROVAL_RECORD.value,
    EventType.SESSION_CLOSE.value,
}


class JsonlIngestClient(_FailsOnRecordLoss, IngestClient):
    """Append-only JSONL local backend. See ADR-011."""

    def __init__(
        self,
        *,
        data_dir: str | os.PathLike[str] | None = None,
        fsync: str = "chain",
        idempotency: IdempotencyStore | None = None,
        chains: ChainRegistry | None = None,
        seal_sessions: bool = True,
        on_record_loss: str | None = None,
    ) -> None:
        self._set_on_record_loss(on_record_loss)
        if fsync not in _FSYNC_MODES:
            raise ValueError(f"ROOTSIGN_JSONL_FSYNC must be one of {_FSYNC_MODES}, got {fsync!r}")
        self._data_dir = Path(data_dir if data_dir is not None else DEFAULT_DATA_DIR).expanduser()
        self._fsync = fsync
        self._idempotency = idempotency if idempotency is not None else IdempotencyStore()
        # Shared with the cloud transport when this client is its spool
        # (ADR-013 Decision 4) — pass a registry in to share one chain.
        self._chains = chains if chains is not None else ChainRegistry()
        # Serializes sequence assignment + file writes (mirrors
        # LocalIngestClient._handle_lock). Single writer per session file.
        self._lock = asyncio.Lock()
        # Per open session, the lines written so far, as read back: what the
        # seal is computed from at close (ADR-016). Actions keep only the
        # fields the seal reads.
        self._sealing: dict[str, list[dict[str, Any]]] = {}
        # False when this writer is the cloud transport's spool: the transport
        # saw the whole session and seals its close; the spool adopts that.
        self._seal_sessions = bool(seal_sessions)
        # Sessions this client wrote a SESSION_CLOSE for. Anything later for
        # one of them is refused, not appended after its seal. One id per
        # closed session, the same lifetime as the ChainRegistry's state.
        self._closed: set[str] = set()

    @property
    def idempotency(self) -> IdempotencyStore:
        """Exposed for tests that want to inspect or seed the cache."""
        return self._idempotency

    def _session_path(self, session_id: str) -> Path:
        return self._data_dir / "sessions" / f"{session_id}.jsonl"

    async def handle(self, envelope: dict[str, Any]) -> IngestResponse:
        try:
            return await self._handle(envelope)
        except Exception as exc:
            self._raise_if_lost(envelope, exc)
            raise

    async def _handle(self, envelope: dict[str, Any]) -> IngestResponse:
        event_id = UUID(str(envelope["event_id"]))
        event_type = envelope["event_type"]
        session_id = str(envelope["session_id"])
        emitted_at = _parse_dt(envelope.get("emitted_at"))

        # Idempotency (Decision 5 / T2.3): a duplicate event_id within the
        # process is dropped — no line written — with a DUPLICATE_EVENT reject.
        if await self._idempotency.get(event_id) is not None:
            return IngestResponse.rejected(
                event_id=event_id,
                error_code=ErrorCode.DUPLICATE_EVENT,
                error_message=f"event_id {event_id} already handled (jsonl backend, in-process)",
                retryable=False,
            )

        async with self._lock:
            if session_id in self._closed:
                # Before the chain advances or a line is written.
                return IngestResponse.rejected(
                    event_id=event_id,
                    error_code=ErrorCode.SESSION_CLOSED,
                    error_message=(
                        f"session_id={session_id} is closed: nothing is written after its "
                        "SESSION_CLOSE (jsonl backend)"
                    ),
                    retryable=False,
                )
            if event_type == EventType.ACTION_RECORD.value:
                response, record = self._build_action(envelope, event_id, session_id)
            else:
                response, record = self._build_non_action(
                    envelope, event_id, event_type, session_id
                )
                if event_type == EventType.SESSION_CLOSE.value:
                    record = self._sealed_close(session_id, record)
            line = self._append_line(session_id, record, do_fsync=self._should_fsync(event_type))
            self._track_for_seal(session_id, event_type, line)
            if event_type == EventType.SESSION_CLOSE.value:
                self._closed.add(session_id)

        await self._idempotency.set(event_id, response, emitted_at)
        return response

    def _build_action(
        self, envelope: dict[str, Any], event_id: UUID, session_id: str
    ) -> tuple[IngestResponse, dict[str, Any]]:
        payload = envelope.get("payload") or {}
        # One sealer for every client-side backend (T2.3). Mints the id,
        # assigns the sequence, links prev -> self via the frozen formula —
        # or adopts a seal the payload already carries.
        sealed = self._chains.seal(session_id, payload)
        action_id = sealed.action_id
        seq = sealed.sequence_number
        prev = sealed.prev_action_hash
        self_hash = sealed.self_hash

        # Flat record — verify_session_local reads the canonical fields at the
        # top level. Envelope metadata + redacted payloads ride along so the
        # line is a complete, bindable replay artifact (ADR-006 payload↔hash).
        record = {
            "schema_version": envelope.get("schema_version"),
            "sdk_version": envelope.get("sdk_version"),
            "event_type": EventType.ACTION_RECORD.value,
            "event_id": str(event_id),
            "emitted_at": envelope.get("emitted_at"),
            "agent_id": envelope.get("agent_id"),
            "session_id": session_id,
            "action_id": str(action_id),
            "tool_name": payload["tool_name"],
            "input_hash": payload["input_hash"],
            "output_hash": payload.get("output_hash"),
            "prev_action_hash": prev,
            "timestamp": payload["timestamp"],
            "sequence_number": seq,
            "self_hash": self_hash,
            "input_redacted": payload.get("input_redacted"),
            "output_redacted": payload.get("output_redacted"),
            "authorization_status": payload.get("authorization_status", "auto_authorized"),
            "decision_id": payload.get("decision_id"),
            # Non-canonical (excluded from `self_hash` by ADR-001) but part of
            # the wire payload, so they have to be here or the spool is lossy:
            # `rootsign-admin sync` rebuilds its envelopes from this line, and a
            # field the writer dropped is a field the store never receives. The
            # SDK does not emit either today — only the Phase 0 ingest API
            # accepts them — which is exactly why it would have gone unnoticed.
            "duration_ms": payload.get("duration_ms"),
            "policy_id": payload.get("policy_id"),
        }
        response = IngestResponse.accepted(
            event_id=event_id,
            entity_id=action_id,
            sequence_number=seq,
            self_hash=self_hash,
        )
        return response, record

    def _build_non_action(
        self, envelope: dict[str, Any], event_id: UUID, event_type: str, session_id: str
    ) -> tuple[IngestResponse, dict[str, Any]]:
        # SESSION_OPEN/CLOSE, DECISION_RECORD, APPROVAL_RECORD: append the
        # envelope as-is (nested payload). verify filters these out. DECISION
        # needs a real entity_id back (the decorator stashes it as the pending
        # decision_id), so we mint one and persist it on the written line.
        record = dict(envelope)
        entity_id: UUID | None = None
        if event_type == EventType.DECISION_RECORD.value:
            # Keep an id the cloud transport minted (spec §3.3): as its spool,
            # this file must hold the decision under the id the store gets.
            given = (envelope.get("payload") or {}).get("decision_id")
            entity_id = UUID(str(given)) if given is not None else new_record_id()
            record = {**record, "decision_id": str(entity_id)}
        elif event_type == EventType.APPROVAL_RECORD.value:
            entity_id = new_record_id()
            record = {**record, "approval_id": str(entity_id)}
        response = IngestResponse.accepted(event_id=event_id, entity_id=entity_id)
        return response, record

    def _track_for_seal(self, session_id: str, event_type: str, line: str) -> None:
        """Keep what was written for a session this client opened, as written."""
        if event_type == EventType.SESSION_OPEN.value and self._seal_sessions:
            self._sealing[session_id] = []
        written = self._sealing.get(session_id)
        if written is None:
            return
        if event_type == EventType.SESSION_CLOSE.value:
            del self._sealing[session_id]
            return
        record = json.loads(line)
        if event_type == EventType.ACTION_RECORD.value:
            record = {"event_type": event_type, **{f: record.get(f) for f in ACTION_SEAL_FIELDS}}
        written.append(record)

    def _sealed_close(self, session_id: str, record: dict[str, Any]) -> dict[str, Any]:
        """The close line with its seal: adopted if it has one, computed if this client can."""
        payload = record.get("payload") or {}
        if payload.get("seal") is not None or session_id not in self._sealing:
            return record
        facts = jsonl_session_facts(self._sealing[session_id], status=payload.get("status"))
        seal = compute_seal(facts, final_sequence=total_actions(payload))
        return {**record, "payload": {**payload, "seal": seal}}

    def append_annotation(self, session_id: str, record: dict[str, Any]) -> None:
        """Append a non-envelope line to a session file.

        Used by the cloud transport's loss ledger (ADR-013 Decision 4a) to
        document records that never reached disk. Not an ingest path: no
        idempotency, no chain advance, no response. Both verifiers rebuild the
        chain from ACTION_RECORD lines, so an annotation is inert to them.

        Raises `OSError` if the file is still unwritable — the caller decides
        what to do about a session file that cannot even take its own epitaph.
        """
        self._append_line(session_id, record, do_fsync=True)

    def _should_fsync(self, event_type: str) -> bool:
        if self._fsync == "always":
            return True
        if self._fsync == "never":
            return False
        return event_type in _CHAIN_CRITICAL  # "chain"

    def _append_line(self, session_id: str, record: dict[str, Any], *, do_fsync: bool) -> str:
        path = self._session_path(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
        # O_APPEND plus the single-writer contract keeps appends in order,
        # including when the OS requires several writes for one line; fsync per
        # policy so a crash never loses a chain-critical link to the page cache.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            write_all(fd, line.encode("utf-8"))
            if do_fsync:
                os.fsync(fd)
        finally:
            os.close(fd)
        return line


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.now(timezone.utc)
