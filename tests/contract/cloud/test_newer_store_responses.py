"""A store newer than the client: response fields and error codes it does not know.

Spec §9.1 makes a new optional response field a minor change, and §9.3 lets the
error registry grow, with one client rule: honour the `retryable` flag the store
sent rather than guessing from the code, and never crash on an unknown value.
The client parsed each response with its strict model, so either change made the
whole batch read as malformed, and records the store had accepted were retried
and spooled. These tests pin the rule.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from rootsign.ingest.schemas import ErrorCode
from tests.contract.cloud.test_http_transport import _client, _session
from tests.support.mock_ingest_store import MockIngestStore


@pytest.fixture
def store() -> MockIngestStore:
    return MockIngestStore()


@pytest.fixture
def recorded_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry without sleeping: the delay is not what these tests are about."""
    from rootsign.sdk import client as client_module

    monkeypatch.setattr(client_module, "_backoff_delay", lambda attempt, retry_after: 0.0)


def _answer_once(store: MockIngestStore, event_id: str, answer: dict[str, Any]) -> None:
    """The store answers this event with `answer` the first time it sees it."""
    original, sent = store._ingest, []

    def ingest(envelope: dict[str, Any]) -> dict[str, Any]:
        if envelope["event_id"] == event_id and not sent:
            sent.append(event_id)
            return {"event_id": event_id, **answer}
        return original(envelope)

    store._ingest = ingest  # type: ignore[method-assign]


async def test_a_response_field_the_client_does_not_know_is_ignored(store, tmp_path):
    original = store._answer

    def newer(batch):
        return [
            {**a, "error_details": [{"field": "payload.x", "reason": "bad"}], "hint": "v1.9"}
            for a in original(batch)
        ]

    store._answer = newer  # type: ignore[method-assign]
    session_id = uuid4()
    envelopes = _session(uuid4(), session_id, actions=3)
    client = _client(store, max_retries=3, spool_dir=str(tmp_path))

    responses = await client.handle_batch(envelopes)
    await client.close()

    assert [r.status for r in responses] == ["accepted"] * len(envelopes)
    assert store.batch_sizes == [len(envelopes)], "a newer response was retried"
    assert client.is_spooling is False
    assert [p["sequence_number"] for p in store.actions_for(session_id)] == [1, 2, 3]


async def test_an_unknown_retryable_code_is_retried(store, recorded_delays, tmp_path):
    envelopes = _session(uuid4(), uuid4(), actions=2)
    _answer_once(
        store,
        envelopes[1]["event_id"],
        {
            "status": "rejected",
            "error_code": "QUOTA_EXCEEDED",
            "error_message": "daily quota reached",
            "retryable": True,
        },
    )
    client = _client(store, max_retries=3, spool_dir=str(tmp_path))

    responses = await client.handle_batch(envelopes)
    await client.close()

    assert [r.status for r in responses] == ["accepted"] * len(envelopes)
    assert store.batch_sizes == [len(envelopes), 2], "not the failure and its held close"


async def test_an_unknown_refusal_is_kept_by_name_and_not_retried(store, tmp_path):
    envelopes = _session(uuid4(), uuid4(), actions=2)
    _answer_once(
        store,
        envelopes[1]["event_id"],
        {
            "status": "rejected",
            "error_code": "POLICY_DENIED",
            "error_message": "tool not permitted for this agent",
            "retryable": False,
        },
    )
    client = _client(store, max_retries=3, spool_dir=str(tmp_path))

    responses = await client.handle_batch(envelopes)
    await client.close()

    refused = responses[1]
    assert refused.status == "rejected" and refused.retryable is False
    assert refused.error_code is ErrorCode.VALIDATION_ERROR
    assert refused.error_message == "POLICY_DENIED: tool not permitted for this agent"
    assert store.batch_sizes == [len(envelopes)]
    assert client.is_spooling is False


async def test_a_body_that_is_not_objects_is_still_malformed(store, tmp_path):
    store._answer = lambda batch: ["accepted"] * len(batch)  # type: ignore[method-assign]
    envelopes = _session(uuid4(), uuid4(), actions=1)
    client = _client(store, max_retries=1, spool_dir=str(tmp_path))

    await client.handle_batch(envelopes)
    await client.close()

    assert client.is_spooling is True, "a malformed body is an outage: spool, do not drop"
    assert store.accepted == [], "the store's answers were never read as acceptances"


@pytest.mark.parametrize(
    ("retryable", "reads_as"),
    [(True, ErrorCode.INTERNAL_ERROR), (False, ErrorCode.VALIDATION_ERROR)],
)
def test_an_unknown_code_reads_as_undelivered_or_refused_by_its_flag(retryable, reads_as):
    """The class decides more than retries: `session()` fails closed on a refused
    open and only warns on an undelivered one, so the mapping must follow the flag."""
    from rootsign.sdk.client import _response_from_wire

    response = _response_from_wire(
        {
            "status": "rejected",
            "event_id": str(uuid4()),
            "error_code": "QUOTA_EXCEEDED",
            "error_message": "daily quota reached",
            "retryable": retryable,
            "error_details": [],
        }
    )
    assert response.error_code is reads_as
    assert response.retryable is retryable
    assert response.error_message == "QUOTA_EXCEEDED: daily quota reached"
