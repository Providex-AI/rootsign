"""The SDK counts every action it tries to record, whatever the store does with it.

`total_actions` in SESSION_CLOSE is `ctx.current_sequence`, and ADR-016 makes it
the seal's `final_sequence`: the SDK's own count of the session's actions,
which the store must not decide. Audit #9 had the counter tally only accepted
records, to keep the AC-3.11 reconciliation warning quiet on a failed ingest.
That let PostgreSQL, which numbers records as it writes them, lose a write
with no gap in the chain and a seal that agreed (VALID). Counting every attempt
makes a lost or refused record show as INCOMPLETE, and the reconciliation
warning at close is then the same signal, no longer spurious.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from rootsign.errors import RecordPersistenceError
from rootsign.ingest.schemas import ErrorCode, IngestResponse
from rootsign.sdk.context import SessionContext
from rootsign.sdk.decorator import _try_ingest


def _client_returning(response) -> MagicMock:
    client = MagicMock()
    client.handle = AsyncMock(return_value=response)
    return client


def _client_raising(exc: Exception) -> MagicMock:
    client = MagicMock()
    client.handle = AsyncMock(side_effect=exc)
    return client


async def _emit(client, ctx) -> object:
    return await _try_ingest(
        client=client,
        ctx=ctx,
        tool_name="do_thing",
        input_hash="a" * 64,
        output_hash=None,
        redacted_input={"x": 1},
        redacted_output=None,
        timestamp=datetime.now(timezone.utc),
    )


class TestEveryAttemptCounts:
    async def test_accepted_advances_counter(self):
        ctx = SessionContext(agent_id=uuid4())
        accepted = IngestResponse.accepted(event_id=uuid4(), entity_id=uuid4(), sequence_number=1)
        await _emit(_client_returning(accepted), ctx)
        assert ctx.current_sequence == 1
        await _emit(_client_returning(accepted), ctx)
        assert ctx.current_sequence == 2

    async def test_a_refused_record_counts(self):
        ctx = SessionContext(agent_id=uuid4())
        rejected = IngestResponse.rejected(
            event_id=uuid4(),
            error_code=ErrorCode.VALIDATION_ERROR,
            error_message="bad",
            retryable=False,
        )
        await _emit(_client_returning(rejected), ctx)
        assert ctx.current_sequence == 1

    async def test_a_failed_write_counts(self):
        """ADR-002: the failure is swallowed (return None), but it still counts."""
        ctx = SessionContext(agent_id=uuid4())
        result = await _emit(_client_raising(RuntimeError("connection dropped")), ctx)
        assert result is None
        assert ctx.current_sequence == 1

    async def test_a_record_lost_under_on_record_loss_fail_counts(self):
        """The error reaches the caller, and the session's close still counts it."""
        ctx = SessionContext(agent_id=uuid4())
        with pytest.raises(RecordPersistenceError):
            await _emit(_client_raising(RecordPersistenceError("nowhere to write")), ctx)
        assert ctx.current_sequence == 1

    async def test_a_mixed_stream_counts_every_attempt(self):
        ctx = SessionContext(agent_id=uuid4())
        accepted = IngestResponse.accepted(event_id=uuid4(), entity_id=uuid4())
        rejected = IngestResponse.rejected(
            event_id=uuid4(),
            error_code=ErrorCode.VALIDATION_ERROR,
            error_message="bad",
            retryable=False,
        )
        await _emit(_client_returning(accepted), ctx)
        await _emit(_client_raising(RuntimeError("boom")), ctx)
        await _emit(_client_returning(rejected), ctx)
        await _emit(_client_returning(accepted), ctx)
        assert ctx.current_sequence == 4
