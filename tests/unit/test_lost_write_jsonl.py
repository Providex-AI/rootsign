"""On JSONL a write that fails leaves a gap exactly where it happened.

The writer numbers the record before it appends the line, so the next record
names a parent that was never written, and verify reports INCOMPLETE at that
sequence. Since the SDK counts every attempt, the close's `total_actions`
matches the chain's length, so the seal agrees with the chain about the end.
"""

from __future__ import annotations

import json
from uuid import uuid4

import rootsign
from rootsign.sdk.chain import verify_session_local
from rootsign.sdk.jsonl_client import JsonlIngestClient
from rootsign.verdict import Verdict


async def test_a_failed_append_is_a_gap_at_its_own_sequence(tmp_path):
    client = JsonlIngestClient(data_dir=tmp_path)
    real_append, actions = client._append_line, []

    def append(session_id, record, *, do_fsync):
        if record.get("event_type") == "ACTION_RECORD":
            actions.append(record)
            if len(actions) == 2:
                raise OSError(28, "No space left on device")
        return real_append(session_id, record, do_fsync=do_fsync)

    client._append_line = append
    async with rootsign.session(agent_id=uuid4(), client=client) as ctx:

        @rootsign.trace(ingest_client=client, session_context=ctx)
        async def pay(n: int) -> str:
            return f"paid {n}"

        for n in (1, 2, 3):
            await pay(n)
    path = client._session_path(str(ctx.session_id))

    for require_seal in (False, True):
        result = verify_session_local(str(path), require_seal=require_seal)
        assert result.verdict is Verdict.INCOMPLETE
        assert result.missing_ranges == [(2, 2)]

    close = json.loads(path.read_text().splitlines()[-1])
    assert close["event_type"] == "SESSION_CLOSE"
    assert close["payload"]["metadata"]["total_actions"] == 3
    assert close["payload"]["seal"]["final_sequence"] == 3
