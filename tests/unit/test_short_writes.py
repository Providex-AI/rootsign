"""Short writes are legal OS results; accepting truncated evidence is not."""

import errno
import json
import os
from uuid import uuid4

import pytest

from rootsign.sdk._file_io import write_all
from rootsign.sdk.chain import verify_session_local
from rootsign.sdk.jsonl_client import JsonlIngestClient
from rootsign.sdk.jsonl_registry import find_agent, get_or_create_agent
from rootsign.verdict import Verdict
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


def _disk_full_after(monkeypatch, partial: int):
    """The next write lands `partial` bytes, then the disk is full. Undo to recover."""
    write, calls = os.write, []

    def failing(fd, data):
        calls.append(len(data))
        if len(calls) == 1:
            return write(fd, data[:partial])
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "write", failing)


def _action(tool: str) -> dict:
    return {
        "tool_name": tool,
        "input_hash": "a" * 64,
        "timestamp": "2026-12-11T00:00:00+00:00",
    }


async def test_a_failed_partial_write_does_not_corrupt_the_next_record(tmp_path, monkeypatch):
    """The lost record is a gap (INCOMPLETE), not an unparseable line (TAMPERED)."""
    client = JsonlIngestClient(data_dir=tmp_path)
    agent, session = uuid4(), uuid4()
    path = tmp_path / "sessions" / f"{session}.jsonl"

    await client.handle(make_envelope("SESSION_OPEN", agent, session, {"objective": "fixture"}))
    await client.handle(make_envelope("ACTION_RECORD", agent, session, _action("first")))
    before = path.read_bytes()

    with monkeypatch.context() as patch:
        _disk_full_after(patch, partial=13)
        with pytest.raises(OSError) as lost:
            await client.handle(make_envelope("ACTION_RECORD", agent, session, _action("lost")))
    assert lost.value.errno == errno.ENOSPC
    assert path.read_bytes() == before

    response = await client.handle(make_envelope("ACTION_RECORD", agent, session, _action("third")))
    assert response.status == "accepted"
    await client.handle(make_envelope("SESSION_CLOSE", agent, session, {"status": "completed"}))

    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["tool_name"] for r in records if r["event_type"] == "ACTION_RECORD"] == [
        "first",
        "third",
    ]
    result = verify_session_local(str(path))
    assert result.verdict is Verdict.INCOMPLETE
    assert result.missing_ranges == [(2, 2)]


def test_a_failed_partial_registration_leaves_the_registry_readable(tmp_path, monkeypatch):
    kept = get_or_create_agent(tmp_path, name="kept", environment="development")
    with monkeypatch.context() as patch:
        _disk_full_after(patch, partial=13)
        with pytest.raises(OSError):
            get_or_create_agent(tmp_path, name="lost", environment="development")

    retried = get_or_create_agent(tmp_path, name="lost", environment="development")
    assert find_agent(tmp_path, name="kept", environment="development") == kept
    assert find_agent(tmp_path, name="lost", environment="development") == retried


def test_a_failed_rollback_does_not_hide_why_the_write_failed(tmp_path, monkeypatch):
    def refuse(fd, length):
        raise OSError(errno.EIO, "truncate failed")

    fd = os.open(tmp_path / "f", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with monkeypatch.context() as patch:
            _disk_full_after(patch, partial=3)
            patch.setattr(os, "ftruncate", refuse)
            with pytest.raises(OSError) as failure:
                write_all(fd, b"record\n")
    finally:
        os.close(fd)
    assert failure.value.errno == errno.ENOSPC
    assert any("truncate failed" in note for note in failure.value.__notes__)
