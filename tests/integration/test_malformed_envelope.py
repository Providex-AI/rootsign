"""A malformed envelope is refused, and nothing is stored (ingest handler, step 1).

When the envelope itself fails validation, the handler answers VALIDATION_ERROR
and stops. The response must still name an event, so `_safe_event_id` echoes the
envelope's `event_id` when it parses and the nil UUID when it does not. That nil
UUID lives only in the refusal: no session, action, decision or approval is
written, and nothing is remembered for idempotency, so the same event can still
be sent correctly afterwards. A pattern scan read the fallback as "a zero-UUID
record that looks like data"; this pins that it is an error path, not a data path.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from rootsign.ingest import IdempotencyStore, IngestHandler
from rootsign.ingest.schemas import ErrorCode
from tests.conftest import make_envelope

pytestmark = pytest.mark.integration

NIL = UUID(int=0)
TABLES = ("sessions", "actions", "decisions", "approvals")


async def _stored(db) -> dict[str, int]:
    return {
        table: (await db.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
        for table in TABLES
    }


def _open(agent_id) -> dict:
    return make_envelope("SESSION_OPEN", agent_id, uuid4(), {"objective": "pay supplier"})


@pytest.mark.parametrize(
    ("break_it", "echoed"),
    [
        (lambda e: e.update(event_id="not-a-uuid"), "nil"),
        (lambda e: e.pop("event_id"), "nil"),
        (lambda e: e.update(event_id=12345), "nil"),
        (lambda e: e.pop("schema_version"), "own"),
    ],
    ids=["unparseable-event-id", "missing-event-id", "non-string-event-id", "other-field"],
)
async def test_a_malformed_envelope_is_refused_and_nothing_is_stored(
    clean_db, seeded_agent, break_it, echoed
):
    handler = IngestHandler(db=clean_db, idempotency=IdempotencyStore())
    envelope = _open(seeded_agent.agent_id)
    own_id = UUID(envelope["event_id"])
    break_it(envelope)

    response = await handler.handle(envelope)

    assert response.status == "rejected"
    assert response.error_code is ErrorCode.VALIDATION_ERROR
    assert response.retryable is False
    assert response.error_message.startswith("envelope validation failed:")
    assert response.event_id == (NIL if echoed == "nil" else own_id)
    assert await _stored(clean_db) == dict.fromkeys(TABLES, 0)


async def test_the_refusal_leaves_no_trace_the_corrected_event_meets(clean_db, seeded_agent):
    """Not stored, and not remembered: the same event_id is accepted once it is valid."""
    handler = IngestHandler(db=clean_db, idempotency=IdempotencyStore())
    envelope = _open(seeded_agent.agent_id)
    broken = {k: v for k, v in envelope.items() if k != "schema_version"}

    assert (await handler.handle(broken)).status == "rejected"
    accepted = await handler.handle(envelope)

    assert accepted.status == "accepted"
    assert accepted.event_id == UUID(envelope["event_id"])
    assert (await _stored(clean_db))["sessions"] == 1
