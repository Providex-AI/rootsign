"""Short writes are legal OS results; accepting truncated evidence is not."""

import json
import os
from uuid import uuid4

import pytest

from rootsign.sdk.chain import verify_session_local
from rootsign.sdk.jsonl_client import JsonlIngestClient
from rootsign.sdk.jsonl_registry import find_agent, get_or_create_agent
from tests.conftest import make_envelope


@pytest.fixture
def short_writes(monkeypatch):
    write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: write(fd, data[:13]))


async def test_short_writes_preserve_a_complete_sealed_session(tmp_path, short_writes):
    client = JsonlIngestClient(data_dir=tmp_path)
    agent, session = uuid4(), uuid4()
    for kind, payload in [
        ("SESSION_OPEN", {"objective": "short write fixture"}),
        (
            "ACTION_RECORD",
            {
                "tool_name": "lookup",
                "input_hash": "a" * 64,
                "timestamp": "2026-12-11T00:00:00+00:00",
            },
        ),
        ("SESSION_CLOSE", {"status": "completed"}),
    ]:
        response = await client.handle(make_envelope(kind, agent, session, payload))
        assert response.status == "accepted"
    path = tmp_path / "sessions" / f"{session}.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(records) == 3
    result = verify_session_local(str(path), require_seal=True)
    assert result.valid and result.sealed


def test_registry_short_write_does_not_lose_the_agent(tmp_path, short_writes):
    agent = get_or_create_agent(tmp_path, name="fixture-agent", environment="development")
    assert find_agent(tmp_path, name="fixture-agent", environment="development") == agent


async def test_zero_progress_is_a_write_failure(tmp_path, monkeypatch):
    client = JsonlIngestClient(data_dir=tmp_path, on_record_loss="fail")
    monkeypatch.setattr(os, "write", lambda fd, data: 0)
    from rootsign.errors import RecordPersistenceError

    with pytest.raises(RecordPersistenceError):
        await client.handle(make_envelope("SESSION_OPEN", uuid4(), uuid4(), {}))
