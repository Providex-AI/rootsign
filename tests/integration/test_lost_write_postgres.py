"""A record the PostgreSQL store never got reads INCOMPLETE, not VALID.

PostgreSQL numbers records as it writes them, so a write that fails leaves no
gap in the chain. The SDK used to count only the actions the store accepted,
so the seal agreed with the shorter chain and the session verified VALID and
sealed, with the loss only in the agent's log. The SDK now counts every action
it tries to record, the seal's `final_sequence` exceeds what the store holds,
and verify says so without claiming to know which record is missing.
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import text

import rootsign
from rootsign.errors import RecordPersistenceError
from rootsign.sdk.chain import verify_session
from rootsign.sdk.cli import _print_result
from rootsign.sdk.client import LocalIngestClient
from rootsign.verdict import Verdict
from tests.support.docs_pages import page_text

pytestmark = pytest.mark.integration


async def _session_losing_the_second_write(db, agent_id):
    client = LocalIngestClient(db=db)
    real_handle, actions = client.handle, []

    async def handle(envelope):
        if envelope.get("event_type") == "ACTION_RECORD":
            actions.append(envelope)
            if len(actions) == 2:
                raise ConnectionError("database connection dropped")
        return await real_handle(envelope)

    client.handle = handle
    async with rootsign.session(agent_id=agent_id, client=client) as ctx:

        @rootsign.trace(ingest_client=client, session_context=ctx)
        async def pay(n: int) -> str:
            return f"paid {n}"

        for n in (1, 2, 3):
            await pay(n)
        session_id = ctx.session_id
    await db.commit()
    return session_id


async def test_a_lost_write_reads_incomplete(clean_db, seeded_agent, caplog):
    with caplog.at_level(logging.WARNING):
        session_id = await _session_losing_the_second_write(clean_db, seeded_agent.agent_id)

    stored = (
        await clean_db.execute(
            text(
                "SELECT input_redacted FROM actions WHERE session_id = :s ORDER BY sequence_number"
            ),
            {"s": session_id},
        )
    ).scalars()
    assert [row["args"] for row in stored] == [[1], [3]]

    result = await verify_session(session_id, clean_db)
    assert result.verdict is Verdict.INCOMPLETE
    assert result.error == "1 record(s) missing: the agent counted 3 action(s), the store holds 2"
    assert f"the detail reads `{result.error}`" in page_text("guides/verify.mdx")
    assert result.seal.position_unknown
    # The store's own reconciliation at close says the same, and is no longer spurious.
    assert "session_close action_count mismatch" in caplog.text


async def test_the_cli_does_not_claim_to_know_which_record(clean_db, seeded_agent, capsys):
    session_id = await _session_losing_the_second_write(clean_db, seeded_agent.agent_id)

    _print_result(await verify_session(session_id, clean_db))

    out = capsys.readouterr().out
    assert "INCOMPLETE ⚠  —  2 records present and intact, but the chain is missing records" in out
    assert "The store numbers records as it writes them, so it cannot say which" in out
    assert "missing from the end" not in out


async def test_a_session_with_no_loss_is_unchanged(clean_db, seeded_agent):
    client = LocalIngestClient(db=clean_db)
    async with rootsign.session(agent_id=seeded_agent.agent_id, client=client) as ctx:

        @rootsign.trace(ingest_client=client, session_context=ctx)
        async def pay(n: int) -> str:
            return f"paid {n}"

        for n in (1, 2, 3):
            await pay(n)
        session_id = ctx.session_id
    await clean_db.commit()

    result = await verify_session(session_id, clean_db, require_seal=True)
    assert result.verdict is Verdict.VALID and result.seal.detail == "sealed at record 3"


async def test_under_on_record_loss_fail_the_agent_stops(clean_db, seeded_agent):
    """The write fails inside the store, so the client raises RecordPersistenceError."""
    client = LocalIngestClient(db=clean_db, on_record_loss="fail")
    real_handle, actions, ran = client._handler.handle, [], []

    async def handle(envelope):
        if envelope.get("event_type") == "ACTION_RECORD":
            actions.append(envelope)
            if len(actions) == 2:
                raise ConnectionError("database connection dropped")
        return await real_handle(envelope)

    client._handler.handle = handle
    with pytest.raises(RecordPersistenceError, match="ConnectionError: database connection"):
        async with rootsign.session(agent_id=seeded_agent.agent_id, client=client) as ctx:

            @rootsign.trace(ingest_client=client, session_context=ctx)
            async def pay(n: int) -> str:
                ran.append(n)
                return f"paid {n}"

            for n in (1, 2, 3):
                await pay(n)
    await clean_db.commit()

    assert ran == [1, 2], "the third call never ran"
    status = (
        await clean_db.execute(
            text("SELECT status FROM sessions WHERE session_id = :s"), {"s": ctx.session_id}
        )
    ).scalar_one()
    assert status == "failed"
    result = await verify_session(ctx.session_id, clean_db)
    assert result.verdict is Verdict.INCOMPLETE
    assert result.error == "1 record(s) missing: the agent counted 2 action(s), the store holds 1"
