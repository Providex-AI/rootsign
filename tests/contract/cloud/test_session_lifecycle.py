"""The mock store keeps each session's lifecycle (spec §3, §7 rule 9).

A store takes a session's records only while the session is running: never
before its `SESSION_OPEN`, never after its `SESSION_CLOSE`. That rule is what
keeps a sealed session sealed (§8.5), and the PostgreSQL store has always
enforced it. A mock that skipped it hid a way the cloud transport could lose
records: per-element retry resent a transiently refused record after its
session had closed in the same request. Rule 9 closes that: a retryable
refusal holds the rest of a session behind a refused open, and the session's
close behind any other refused record.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from typer.testing import CliRunner

from rootsign.cli import app as admin_app
from rootsign.ingest.schemas import ErrorCode, EventType
from rootsign.sdk.chain import verify_session_local
from rootsign.sdk.client import HttpIngestClient
from rootsign.verdict import Verdict
from tests.conftest import make_envelope
from tests.contract.cloud.test_http_transport import API_KEY, BASE_URL, _client, _session
from tests.support.mock_ingest_store import MockIngestStore
from tests.support.spool_tree import bind_transport

runner = CliRunner()


@pytest.fixture
def store() -> MockIngestStore:
    return MockIngestStore()


async def _post(store: MockIngestStore, envelopes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Straight to the store, past the client's sealing and retry."""
    async with httpx.AsyncClient(transport=store.transport()) as raw:
        response = await raw.post(f"{BASE_URL}/ingest", content=json.dumps(envelopes, default=str))
    return response.json()


def _codes(answers: list[dict[str, Any]]) -> list[str]:
    return [a.get("error_code") or a["status"] for a in answers]


def _refuse_once(store: MockIngestStore, event_id: str) -> None:
    """Refuse one event retryably, the first time only: a transient failure."""
    original, refused = store._ingest, []

    def ingest(envelope: dict[str, Any]) -> dict[str, Any]:
        if envelope["event_id"] == event_id and not refused:
            refused.append(event_id)
            return MockIngestStore._reject(event_id, ErrorCode.STORE_UNAVAILABLE, True)
        return original(envelope)

    store._ingest = ingest  # type: ignore[method-assign]


def _sealed(envelopes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Seal the session the way the transport would, without sending it."""
    client = HttpIngestClient(BASE_URL, API_KEY, enable_spool=False)
    client._seal(envelopes)
    client._seal_sessions(envelopes)
    return envelopes


class TestASessionTakesRecordsOnlyWhileRunning:
    async def test_a_record_for_a_session_never_opened_is_refused(self, store):
        envelope = _sealed(_session(uuid4(), uuid4(), actions=1))[1]
        [answer] = await _post(store, [envelope])
        assert answer["error_code"] == ErrorCode.SESSION_NOT_FOUND.value
        assert answer["retryable"] is False
        assert store.accepted == []

    async def test_nothing_is_added_after_the_close(self, store):
        agent_id, session_id = uuid4(), uuid4()
        open_, *_, close = _sealed(_session(agent_id, session_id, actions=1))
        late = make_envelope("DECISION_RECORD", agent_id, session_id, {"selected_action": "x"})
        second_close = make_envelope("SESSION_CLOSE", agent_id, session_id, {"status": "failed"})

        answers = await _post(store, [open_, close, late, second_close])

        assert _codes(answers) == ["accepted", "accepted", "SESSION_CLOSED", "SESSION_CLOSED"]
        assert answers[2]["error_message"] == f"session_id={session_id} is 'completed', not running"

    async def test_a_session_opens_once(self, store):
        agent_id, session_id = uuid4(), uuid4()
        first = make_envelope("SESSION_OPEN", agent_id, session_id, {"objective": "a"})
        again = make_envelope("SESSION_OPEN", agent_id, session_id, {"objective": "b"})
        assert _codes(await _post(store, [first, again])) == ["accepted", "SESSION_ALREADY_EXISTS"]

    async def test_a_replayed_close_is_a_duplicate_not_a_refusal(self, store):
        """Idempotency comes first (spec §2), so a re-run of sync stays safe."""
        envelopes = _sealed(_session(uuid4(), uuid4(), actions=1))
        await _post(store, envelopes)
        assert _codes(await _post(store, [envelopes[-1]])) == ["DUPLICATE_EVENT"]


class TestARetryableRefusalHoldsWhatItWouldStrand:
    async def test_a_refused_open_holds_the_rest_of_its_session_only(self, store):
        ours, theirs = (_sealed(_session(uuid4(), uuid4(), actions=1)) for _ in range(2))
        _refuse_once(store, ours[0]["event_id"])

        answers = await _post(store, [ours[0], theirs[0], ours[1], theirs[1], ours[2]])

        assert _codes(answers) == [
            "STORE_UNAVAILABLE",
            "accepted",
            "STORE_UNAVAILABLE",
            "accepted",
            "STORE_UNAVAILABLE",
        ]
        held = [answers[2], answers[4]]
        assert all(a["retryable"] and a["error_message"].startswith("held") for a in held)
        assert answers[3]["status"] == "accepted", "another session was held"
        assert [e["event_id"] for e in store.accepted] == [
            theirs[0]["event_id"],
            theirs[1]["event_id"],
        ]

    async def test_a_refused_action_holds_only_its_sessions_close(self, store):
        envelopes = _sealed(_session(uuid4(), uuid4(), actions=3))
        _refuse_once(store, envelopes[1]["event_id"])

        answers = await _post(store, envelopes)

        assert _codes(answers) == [
            "accepted",
            "STORE_UNAVAILABLE",
            "accepted",
            "accepted",
            "STORE_UNAVAILABLE",
        ]
        assert answers[-1]["retryable"] is True and answers[-1]["error_message"].startswith("held")


class TestTheClientLandsEveryRecord:
    async def test_a_transient_failure_on_the_open(self, store, tmp_path):
        agent_id, session_id = uuid4(), uuid4()
        envelopes = _session(agent_id, session_id, actions=4)
        _refuse_once(store, envelopes[0]["event_id"])
        client = _client(store, max_retries=3, spool_dir=str(tmp_path))

        responses = await client.handle_batch(envelopes)
        await client.close()

        assert [r.status for r in responses] == ["accepted"] * len(envelopes)
        assert store.batch_sizes == [len(envelopes), len(envelopes)]
        assert [p["sequence_number"] for p in store.actions_for(session_id)] == [1, 2, 3, 4]
        assert "client" not in store.seals[str(session_id)]

    async def test_a_spooled_session_syncs_whole_through_a_transient_failure(
        self, store, tmp_path, monkeypatch
    ):
        """`rootsign-admin sync` sends a spooled session in one request: open,
        actions, close. A transient failure on one action used to leave it
        refused for good behind an accepted close, on every later sync too."""
        spool = tmp_path / "spool"
        store.sever()
        client = HttpIngestClient(
            BASE_URL, API_KEY, max_retries=1, transport=store.transport(), spool_dir=str(spool)
        )
        agent_id, session_id = uuid4(), uuid4()
        await client.handle_batch(_session(agent_id, session_id, actions=3))
        await client.close()
        store.restore()

        lines = (spool / "sessions" / f"{session_id}.jsonl").read_text().splitlines()
        second_action = json.loads(lines[2])
        assert second_action["sequence_number"] == 2
        _refuse_once(store, second_action["event_id"])
        monkeypatch.setenv("ROOTSIGN_API_KEY", API_KEY)
        bind_transport(monkeypatch, store.transport())

        result = await asyncio.to_thread(
            runner.invoke, admin_app, ["sync", "--spool-dir", str(spool)]
        )

        assert result.exit_code == 0, result.output
        arrived = [e["event_type"] for e in store.accepted]
        assert arrived[-1] == EventType.SESSION_CLOSE.value
        assert [p["sequence_number"] for p in store.actions_for(session_id)] == [1, 3, 2]
        assert "client" not in store.seals[str(session_id)]
        dump = store.dump_chain(str(session_id), tmp_path / "store-copy.jsonl")
        assert verify_session_local(str(dump)).verdict is Verdict.VALID
