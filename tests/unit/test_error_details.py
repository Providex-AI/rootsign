"""`error_details`: why a record was refused, in a form a client can read (spec §4).

A rejection always carried a machine-readable class (`error_code`, `retryable`);
which field failed and why was only in `error_message`, as text. A
VALIDATION_ERROR now lists each failing field as `{field, type, reason}`, with
`field` a dotted path from the envelope root and never the submitted value.
"""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import uuid4

from rootsign.ingest import IdempotencyStore, IngestHandler
from rootsign.ingest.schemas import ErrorCode, ErrorDetail, IngestResponse
from tests.conftest import make_envelope
from tests.contract.cloud.test_http_transport import _client
from tests.support.mock_ingest_store import MockIngestStore

SECRET = "alice@example.com"


def _handler() -> IngestHandler:
    # Validation refuses before the handler touches the database.
    return IngestHandler(db=MagicMock(), idempotency=IdempotencyStore())


def _details(response) -> list[tuple[str, str, str]]:
    return [(d.field, d.type, d.reason) for d in response.error_details]


async def test_an_envelope_field():
    envelope = make_envelope("SESSION_OPEN", uuid4(), uuid4(), {"objective": SECRET})
    envelope.pop("schema_version")

    response = await _handler().handle(envelope)

    assert response.error_code is ErrorCode.VALIDATION_ERROR
    assert _details(response) == [("schema_version", "missing", "Field required")]


async def test_payload_fields_carry_their_path_and_never_the_value():
    envelope = make_envelope(
        "SESSION_OPEN", uuid4(), uuid4(), {"objective": f"{SECRET} " * 200, "user_id": 5}
    )

    response = await _handler().handle(envelope)

    assert _details(response) == [
        ("payload.objective", "string_too_long", "String should have at most 2000 characters"),
        ("payload.user_id", "string_type", "Input should be a valid string"),
    ]
    assert SECRET not in response.model_dump_json()


async def test_an_error_on_the_payload_as_a_whole():
    envelope = make_envelope("SESSION_CLOSE", uuid4(), uuid4(), {"status": "paused"})

    response = await _handler().handle(envelope)

    [(field, kind, reason)] = _details(response)
    assert (field, kind) == ("payload", "value_error")
    assert "status must be one of completed/failed/abandoned" in reason


async def test_other_refusals_carry_none():
    envelope = make_envelope("SESSION_OPEN", uuid4(), uuid4(), {"objective": "x"})
    envelope["schema_version"] = "2.0"

    response = await _handler().handle(envelope)

    assert response.error_code is ErrorCode.SCHEMA_VERSION_MISMATCH
    assert response.error_details is None


async def test_they_reach_the_cloud_client(tmp_path):
    store = MockIngestStore()
    client = _client(store, max_retries=1, spool_dir=str(tmp_path))
    envelope = make_envelope("SESSION_OPEN", uuid4(), uuid4(), {"objective": "x" * 2001})

    [response] = await client.handle_batch([envelope])
    await client.close()

    assert response.status == "rejected" and response.retryable is False
    assert _details(response) == [
        ("payload.objective", "string_too_long", "String should have at most 2000 characters")
    ]


def test_a_key_a_newer_store_adds_to_a_detail_is_ignored():
    response = IngestResponse.model_validate(
        {
            "status": "rejected",
            "event_id": str(uuid4()),
            "error_code": "VALIDATION_ERROR",
            "error_message": "payload validation failed: objective: too long",
            "retryable": False,
            "error_details": [
                {
                    "field": "payload.objective",
                    "type": "string_too_long",
                    "reason": "too long",
                    "limit": 2000,
                }
            ],
        }
    )
    assert response.error_details == [
        ErrorDetail(field="payload.objective", type="string_too_long", reason="too long")
    ]


def test_details_the_client_cannot_read_are_dropped_not_the_response():
    """A store's malformed details must not turn its answer into a malformed batch."""
    from rootsign.sdk.client import _response_from_wire

    response = _response_from_wire(
        {
            "status": "rejected",
            "event_id": str(uuid4()),
            "error_code": "VALIDATION_ERROR",
            "error_message": "payload validation failed: objective: too long",
            "retryable": False,
            "error_details": [{"field": "payload.objective"}],
        }
    )
    assert response.error_code is ErrorCode.VALIDATION_ERROR
    assert response.error_details is None
