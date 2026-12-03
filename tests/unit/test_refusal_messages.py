"""A refused record's contents never reach the refusal message, or the SDK's log.

The handler wrote Pydantic's `errors()` into `error_message`, and each error
carries the offending `input`: for a missing envelope field, the whole envelope,
payload included. The message goes back over the wire and the SDK logs refusals
at WARNING, so an objective, user ID or tool argument could reach the logs of a
record that was never stored. Messages now say `field: reason` only, the form the
SDK's own validation messages already use.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock
from uuid import uuid4

from rootsign.ingest import IdempotencyStore, IngestHandler
from rootsign.sdk.decorator import _warn_if_refused
from tests.conftest import make_envelope

SECRET = "alice@example.com"


def _handler() -> IngestHandler:
    # Validation refuses before the handler touches the database.
    return IngestHandler(db=MagicMock(), idempotency=IdempotencyStore())


def _assert_clean(message: str) -> None:
    assert SECRET not in message
    assert "'input':" not in message and "errors.pydantic.dev" not in message


async def test_a_refused_envelope_names_the_field_not_the_contents():
    envelope = make_envelope("SESSION_OPEN", uuid4(), uuid4(), {"objective": f"email {SECRET}"})
    envelope.pop("schema_version")

    response = await _handler().handle(envelope)

    assert response.error_message == "envelope validation failed: schema_version: Field required"


async def test_a_refused_payload_names_each_field_not_the_contents():
    envelope = make_envelope(
        "SESSION_OPEN", uuid4(), uuid4(), {"objective": f"{SECRET} " * 200, "user_id": 5}
    )

    response = await _handler().handle(envelope)

    assert response.error_message == (
        "payload validation failed: objective: String should have at most 2000 characters; "
        "user_id: Input should be a valid string"
    )
    _assert_clean(response.error_message)


async def test_the_sdk_logs_the_refusal_without_the_contents(caplog):
    envelope = make_envelope(
        "ACTION_RECORD",
        uuid4(),
        uuid4(),
        {"tool_name": "email_customer", "input_redacted": {"to": SECRET}, "input_hash": "x"},
    )
    response = await _handler().handle(envelope)
    assert response.status == "rejected"

    with caplog.at_level(logging.WARNING, logger="rootsign.sdk"):
        _warn_if_refused(response, "ACTION_RECORD for tool 'email_customer'")

    assert "the store refused the ACTION_RECORD" in caplog.text
    _assert_clean(caplog.text)
