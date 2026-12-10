"""On PostgreSQL, the close waits for running calls and counts one that outran it (ADR-016 amendment).

The store already refused a record for a closed session, so a late call could
not land after the seal here; it was dropped with only a WARNING, and the
session verified VALID with the call missing from the evidence. Now the close
waits for it, and a call still running after `ROOTSIGN_SESSION_CLOSE_TIMEOUT`
is counted, so the session reads INCOMPLETE as a lost write does (#124).
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

import rootsign
from rootsign.sdk import facade
from rootsign.sdk.chain import verify_session
from rootsign.sdk.client import LocalIngestClient
from rootsign.verdict import Verdict

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _settings_read_per_call():
    facade._reset_init_config()
    yield
    facade._reset_init_config()


async def _run(db, agent_id, *, slow_for: float):
    client = LocalIngestClient(db=db)
    release = asyncio.Event()

    async with rootsign.session(agent_id=agent_id, client=client) as ctx:

        @rootsign.trace(ingest_client=client, session_context=ctx)
        async def pay(n: int) -> str:
            if n == 2:
                # Runs for `slow_for` seconds, or until the test releases it.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(release.wait(), slow_for)
            return f"paid {n}"

        await pay(1)
        task = asyncio.create_task(pay(2))
        await asyncio.sleep(0)
    release.set()
    await task
    await db.commit()
    return ctx.session_id


async def test_the_close_waits_for_a_running_call(clean_db, seeded_agent):
    # pay(2) finishes on its own after 50ms, well inside the default 30s wait.
    session_id = await _run(clean_db, seeded_agent.agent_id, slow_for=0.05)

    result = await verify_session(session_id, clean_db)
    assert result.verdict is Verdict.VALID, result.error
    assert result.record_count == 2
    assert result.seal.sealed


async def test_a_call_that_outran_the_close_reads_incomplete(clean_db, seeded_agent, monkeypatch):
    monkeypatch.setenv("ROOTSIGN_SESSION_CLOSE_TIMEOUT", "0.05")
    session_id = await _run(clean_db, seeded_agent.agent_id, slow_for=5.0)

    result = await verify_session(session_id, clean_db)
    assert result.verdict is Verdict.INCOMPLETE
    assert result.error == "1 record(s) missing: the agent counted 2 action(s), the store holds 1"
