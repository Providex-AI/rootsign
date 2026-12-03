"""A mock ingest backend that implements `docs/site/reference/ingest-spec-v1.mdx`.

Shared by the cloud contract suite (T2.6) and the kill-network integration
test (T2.7), because two mock stores would drift and the whole value of this
one is that it is *not* a stub that agrees with whatever it is sent: it
validates with the real schemas, dedupes by `event_id`, keeps each session's
lifecycle (spec §3), and verifies the client's seal the way ADR-013
Decision 1 says a real backend must.

The severable transport is the point of reuse — an outage is the same event
whether a contract test triggers it in one request or an integration test
triggers it halfway through a live session.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from pydantic import ValidationError

from rootsign.hashing import compute_action_self_hash
from rootsign.seal import ACTION_SEAL_FIELDS, compute_seal, jsonl_session_facts, total_actions
from rootsign.ingest.schemas import (
    PAYLOAD_SCHEMAS,
    ErrorCode,
    EventType,
    IngestEnvelope,
    validation_details,
)

#: Rejections the store decides deterministically — resending changes nothing,
#: so the client must not retry them and must not spool them.
NON_RETRYABLE = [
    ErrorCode.SCHEMA_VERSION_MISMATCH,
    ErrorCode.UNKNOWN_AGENT,
    ErrorCode.SESSION_NOT_FOUND,
    ErrorCode.SESSION_CLOSED,
    ErrorCode.SESSION_ALREADY_EXISTS,
    ErrorCode.DUPLICATE_EVENT,
    ErrorCode.ACTION_NOT_FOUND,
    ErrorCode.ACTION_ALREADY_RESOLVED,
    ErrorCode.APPROVAL_PARENT_NOT_FOUND,
    ErrorCode.VALIDATION_ERROR,
    ErrorCode.HASH_CHAIN_BROKEN,
]
#: Transient conditions — the same request may well succeed later.
RETRYABLE = [
    ErrorCode.STORE_UNAVAILABLE,
    ErrorCode.WRITE_TIMEOUT,
    ErrorCode.RATE_LIMITED,
    ErrorCode.INTERNAL_ERROR,
]


class MockIngestStore:
    """Minimal ingest backend: validates, dedupes, keeps sessions, *verifies* the seal.

    Deliberately not a fixture-shaped stub. The one behavior that cannot be
    faked usefully is chain verification — if this accepted any `self_hash`,
    the suite would prove only that requests were made.
    """

    def __init__(self) -> None:
        self.requests = 0
        self.batch_sizes: list[int] = []
        self.accepted: list[dict[str, Any]] = []
        self.seen_event_ids: set[str] = set()
        #: Set to an (ErrorCode, retryable) pair to reject everything, or to a
        #: status code to answer at the HTTP level. Cleared to resume service.
        self.reject_all: tuple[ErrorCode, bool] | None = None
        self.http_status: int | None = None
        self.http_headers: dict[str, str] = {}
        #: HTTP status for the *first* request only — the transient-then-fine
        #: shape, without scripting every reply.
        self.first_status: int | None = None
        self.raise_timeout: bool = False
        #: The id the store answered with, by event_id: decisions and approvals
        #: are sealed under it (ADR-016).
        self.entity_ids: dict[str, str] = {}
        #: The store's own seal per closed session, with the client's beside it
        #: under `client` when the two differ (ADR-016 Decision 4).
        self.seals: dict[str, dict[str, Any]] = {}
        #: Each session this store opened: `running`, then its close status.
        self.sessions: dict[str, str] = {}

    # -- transport --------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if self.raise_timeout:
            raise httpx.ReadTimeout("too slow", request=request)
        if self.first_status is not None and self.requests == 1:
            return httpx.Response(self.first_status, headers=self.http_headers)
        if self.http_status is not None:
            return httpx.Response(self.http_status, headers=self.http_headers)

        batch = json.loads(request.content)
        self.batch_sizes.append(len(batch))
        return httpx.Response(200, json=self._answer(batch))

    # -- store ------------------------------------------------------------

    def _answer(self, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Answer each element in order, holding what a retryable refusal would strand.

        Spec §7 rule 9. A session's records need it open, and its close must
        come after them, so after a retryable refusal of a `SESSION_OPEN` the
        rest of that session in the request is held, and after one of any
        other record, its `SESSION_CLOSE` is. A held element is not processed:
        it is answered with the refusal's code and `retryable: true`, and the
        client's per-element retry resends it behind the record that held it.
        Without the hold, the resend meets `SESSION_NOT_FOUND` or
        `SESSION_CLOSED`, neither retryable, and the record is lost.
        """
        #: session_id -> (what is held, the refusal that holds it)
        holds: dict[str, tuple[str, dict[str, Any]]] = {}
        answers = []
        for envelope in batch:
            session_id = str(envelope.get("session_id"))
            event_type = envelope.get("event_type")
            held = holds.get(session_id)
            if held is not None and (
                held[0] == "session" or event_type == EventType.SESSION_CLOSE.value
            ):
                answers.append(self._held(envelope, held[1]))
                continue
            answer = self._ingest(envelope)
            if answer["status"] == "rejected" and answer.get("retryable"):
                scope = "session" if event_type == EventType.SESSION_OPEN.value else "close"
                if held is None or held[0] != "session":
                    holds[session_id] = (scope, answer)
            answers.append(answer)
        return answers

    def _refuse_invalid(
        self, event_id: Any, exc: ValidationError, where: str, root: str
    ) -> dict[str, Any]:
        """VALIDATION_ERROR with its reasons, never the submitted values (spec §4)."""
        details = validation_details(exc, root)
        answer = self._reject(
            event_id,
            ErrorCode.VALIDATION_ERROR,
            False,
            f"{where} validation failed: " + "; ".join(f"{d.field}: {d.reason}" for d in details),
        )
        answer["error_details"] = [detail.model_dump() for detail in details]
        return answer

    def _held(self, envelope: dict[str, Any], refusal: dict[str, Any]) -> dict[str, Any]:
        # The refusal's own code, as sent: it may be one a newer store added.
        return {
            "status": "rejected",
            "event_id": envelope.get("event_id"),
            "error_code": refusal["error_code"],
            "error_message": (
                f"held, not processed: event {refusal['event_id']} of this session was "
                "refused retryably earlier in this request"
            ),
            "retryable": True,
        }

    def _ingest(self, envelope: dict[str, Any]) -> dict[str, Any]:
        event_id = envelope.get("event_id")
        if self.reject_all is not None:
            code, retryable = self.reject_all
            return self._reject(event_id, code, retryable)

        if event_id in self.seen_event_ids:
            # Idempotency by event_id (spec §7.5) — what makes a re-run of
            # `rootsign-admin sync` safe by construction.
            return self._reject(event_id, ErrorCode.DUPLICATE_EVENT, False)

        try:
            validated = IngestEnvelope.model_validate(envelope)
        except ValidationError as exc:
            return self._refuse_invalid(event_id, exc, "envelope", "")
        except Exception as exc:  # noqa: BLE001 - any validation failure is one code
            return self._reject(event_id, ErrorCode.VALIDATION_ERROR, False, str(exc))
        try:
            PAYLOAD_SCHEMAS[validated.event_type].model_validate(envelope["payload"])
        except ValidationError as exc:
            return self._refuse_invalid(event_id, exc, "payload", "payload")

        session_id = str(envelope["session_id"])
        refusal = self._session_refusal(validated.event_type, session_id)
        if refusal is not None:
            return self._reject(event_id, *refusal)

        if validated.event_type is EventType.ACTION_RECORD:
            broken = self._verify_seal(envelope)
            if broken is not None:
                return self._reject(event_id, ErrorCode.HASH_CHAIN_BROKEN, False, broken)

        self.seen_event_ids.add(event_id)
        self.accepted.append(envelope)
        payload = envelope["payload"]
        # Client-minted ids are kept: action ids (ADR-013), decision ids
        # (spec §3.3). Anything else gets one minted here.
        entity_id = payload.get("action_id") or payload.get("decision_id") or str(uuid4())
        self.entity_ids[event_id] = entity_id
        if validated.event_type is EventType.SESSION_OPEN:
            self.sessions[session_id] = "running"
        if validated.event_type is EventType.SESSION_CLOSE:
            self.sessions[session_id] = payload["status"]
            self._seal_session(envelope)
        return {
            "status": "accepted",
            "event_id": event_id,
            "entity_id": entity_id,
            "sequence_number": payload.get("sequence_number"),
            "self_hash": payload.get("self_hash"),
        }

    def _session_refusal(
        self, event_type: EventType, session_id: str
    ) -> tuple[ErrorCode, bool, str] | None:
        """A session opens once and takes records only while running (spec §3).

        The PostgreSQL store's rule (`IngestHandler._require_running_session`),
        with its messages. It is what keeps a sealed session sealed: after
        `SESSION_CLOSE`, nothing more can be added to what the seal covers
        (spec §8.5). Checked after idempotency, so a replayed close still reads
        as `DUPLICATE_EVENT` and a re-run of `rootsign-admin sync` stays safe.
        """
        state = self.sessions.get(session_id)
        if event_type is EventType.SESSION_OPEN:
            if state is None:
                return None
            return (
                ErrorCode.SESSION_ALREADY_EXISTS,
                False,
                f"session_id={session_id} already exists",
            )
        if state is None:
            return ErrorCode.SESSION_NOT_FOUND, False, f"session_id={session_id} not found"
        if state != "running":
            return (
                ErrorCode.SESSION_CLOSED,
                False,
                f"session_id={session_id} is {state!r}, not running",
            )
        return None

    def _seal_session(self, close: dict[str, Any]) -> None:
        """Seal from what this store holds; never trust the client's (spec §8.3).

        A client seal that differs is kept beside the store's, and the close
        is still accepted: a refused close would leave the session open
        forever, and the disagreement is what `verify` reports.
        """
        session_id = str(close["session_id"])
        records = []
        for envelope in self.accepted:
            if str(envelope["session_id"]) != session_id:
                continue
            event_type = envelope["event_type"]
            if event_type == EventType.ACTION_RECORD.value:
                payload = envelope["payload"]
                records.append(
                    {
                        "event_type": event_type,
                        **{f: payload.get(f) for f in ACTION_SEAL_FIELDS},
                        "authorization_status": payload.get(
                            "authorization_status", "auto_authorized"
                        ),
                    }
                )
            else:
                entity = self.entity_ids.get(envelope["event_id"])
                records.append({**envelope, "decision_id": entity, "approval_id": entity})
        payload = close["payload"]
        facts = jsonl_session_facts(records, status=payload.get("status"))
        own = compute_seal(facts, final_sequence=total_actions(payload))
        client = payload.get("seal")
        self.seals[session_id] = own if client in (None, own) else {**own, "client": client}

    def _verify_seal(self, envelope: dict[str, Any]) -> str | None:
        """The server verifies; it does not compute (ADR-013 Decision 1).

        Recomputing would fork the chain: the client already holds a
        `self_hash` for this action, and a store that assigned its own would
        leave two different records for one event.

        **Scope matters as much as the check.** Verification is this record
        against itself — nothing else. A dangling `prev_action_hash` is NOT a
        rejection (spec §8.3): the records after a failed spool write
        legitimately name a predecessor that was never written, and refusing
        them would erase the only evidence anything was lost. It also makes
        batches fragile — element k+1 names k's hash, so rejecting on linkage
        would turn one transient failure into a permanent refusal of
        everything behind it, since `HASH_CHAIN_BROKEN` is not retryable.
        Gaps surface as INCOMPLETE at verify time, which is where they belong.
        """
        payload = envelope["payload"]
        for field in ("action_id", "sequence_number", "prev_action_hash", "self_hash"):
            if field not in payload:
                return f"unsealed ACTION_RECORD: missing {field}"

        recomputed = compute_action_self_hash({**payload, "session_id": envelope["session_id"]})
        if recomputed != payload["self_hash"]:
            return "self_hash does not match the canonical fields"

        return None

    @staticmethod
    def _reject(
        event_id: Any, code: ErrorCode, retryable: bool, detail: str | None = None
    ) -> dict[str, Any]:
        return {
            "status": "rejected",
            "event_id": event_id,
            "error_code": code.value,
            "error_message": detail or f"{code.value} from the mock store",
            "retryable": retryable,
        }

    # -- assertions helper -------------------------------------------------

    def actions_for(self, session_id: str) -> list[dict[str, Any]]:
        return [
            e["payload"]
            for e in self.accepted
            if e["event_type"] == EventType.ACTION_RECORD.value
            and str(e["session_id"]) == str(session_id)
        ]

    def dump_chain(self, session_id: str, path: Path) -> Path:
        """Write what the store holds as a session file, for `verify_session_local`.

        The verifier is the auditor's tool, not a test helper — running the
        store's own copy through it is the end-to-end claim this suite exists
        to make.
        """
        lines = [
            json.dumps(
                {**payload, "session_id": str(session_id), "event_type": "ACTION_RECORD"},
                default=str,
            )
            for payload in self.actions_for(session_id)
        ]
        path.write_text("\n".join(lines) + "\n")
        return path

    # -- the network switch (T2.7) ----------------------------------------

    def sever(self) -> None:
        """Cut the wire. Every subsequent request times out."""
        self.raise_timeout = True

    def restore(self) -> None:
        """Bring it back. Requests are served normally again."""
        self.raise_timeout = False
