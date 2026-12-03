"""`ROOTSIGN_ON_RECORD_LOSS=fail` on the JSONL and PostgreSQL backends.

The cloud transport raises `RecordPersistenceError` for a record it can neither
send nor spool. JSONL and PostgreSQL have no spool, so a write that raised is a
lost record: under `fail` the client raises, so the agent stops instead of
running on with a hole in its evidence. Under the default, `warn`, nothing
changes. A refusal is not a loss: the store answered.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

import rootsign
from rootsign.errors import RecordPersistenceError
from rootsign.sdk.client import HttpIngestClient, ManagedLocalIngestClient, get_ingest_client
from rootsign.sdk.config import SDKSettings
from rootsign.sdk.facade import _build_client
from rootsign.sdk.jsonl_client import JsonlIngestClient
from tests.conftest import make_envelope


def _failing_on(client: JsonlIngestClient, event_type: str, nth: int = 1) -> None:
    real_append, seen = client._append_line, []

    def append(session_id, record, *, do_fsync):
        if record.get("event_type") == event_type:
            seen.append(record)
            if len(seen) == nth:
                raise OSError(28, "No space left on device")
        return real_append(session_id, record, do_fsync=do_fsync)

    client._append_line = append


async def _run(client, calls: int = 2, *, raise_in_body: Exception | None = None):
    ran = []
    async with rootsign.session(agent_id=uuid4(), client=client) as ctx:

        @rootsign.trace(ingest_client=client, session_context=ctx)
        async def pay(n: int) -> str:
            ran.append(n)
            return f"paid {n}"

        for n in range(1, calls + 1):
            await pay(n)
        if raise_in_body is not None:
            raise raise_in_body
    return ran


class TestJsonl:
    async def test_warn_keeps_the_agent_running(self, tmp_path):
        client = JsonlIngestClient(data_dir=tmp_path, on_record_loss="warn")
        _failing_on(client, "ACTION_RECORD")
        assert await _run(client) == [1, 2]

    async def test_fail_stops_the_agent_at_the_lost_write(self, tmp_path):
        client = JsonlIngestClient(data_dir=tmp_path, on_record_loss="fail")
        _failing_on(client, "ACTION_RECORD")
        with pytest.raises(RecordPersistenceError) as raised:
            await _run(client)
        message = str(raised.value)
        assert message.startswith("record for session ")
        assert message.endswith(
            "could not be persisted (OSError: [Errno 28] No space left on device) "
            "and ROOTSIGN_ON_RECORD_LOSS=fail"
        )

    async def test_a_lost_close_raises_after_a_clean_body(self, tmp_path):
        client = JsonlIngestClient(data_dir=tmp_path, on_record_loss="fail")
        _failing_on(client, "SESSION_CLOSE")
        with pytest.raises(RecordPersistenceError):
            await _run(client)

    async def test_a_lost_close_never_hides_the_bodys_own_error(self, tmp_path):
        client = JsonlIngestClient(data_dir=tmp_path, on_record_loss="fail")
        _failing_on(client, "SESSION_CLOSE")
        with pytest.raises(KeyError, match="the body's own error"):
            await _run(client, raise_in_body=KeyError("the body's own error"))

    async def test_a_refusal_is_not_a_loss(self, tmp_path):
        client = JsonlIngestClient(data_dir=tmp_path, on_record_loss="fail")
        envelope = make_envelope("SESSION_OPEN", uuid4(), uuid4(), {"objective": "x"})
        await client.handle(envelope)
        again = await client.handle(envelope)
        assert again.status == "rejected" and again.error_code.value == "DUPLICATE_EVENT"


class TestTheInitPostgresClient:
    async def test_a_store_it_cannot_reach_raises_under_fail(self):
        @asynccontextmanager
        async def unreachable():
            raise ConnectionError("connection refused")
            yield  # pragma: no cover

        client = ManagedLocalIngestClient(session_factory=unreachable, on_record_loss="fail")
        envelope = make_envelope("SESSION_OPEN", uuid4(), uuid4(), {"objective": "x"})
        with pytest.raises(RecordPersistenceError, match="ConnectionError: connection refused"):
            await client.handle(envelope)

    async def test_and_keeps_its_own_error_under_warn(self):
        @asynccontextmanager
        async def unreachable():
            raise ConnectionError("connection refused")
            yield  # pragma: no cover

        client = ManagedLocalIngestClient(session_factory=unreachable, on_record_loss="warn")
        envelope = make_envelope("SESSION_OPEN", uuid4(), uuid4(), {"objective": "x"})
        with pytest.raises(ConnectionError):
            await client.handle(envelope)


class TestTheSettingReachesEveryClient:
    def test_the_factory_passes_it_to_jsonl(self, tmp_path):
        settings = SDKSettings(BACKEND="jsonl", DATA_DIR=str(tmp_path), ON_RECORD_LOSS="fail")
        assert get_ingest_client(settings=settings).on_record_loss == "fail"

    def test_the_factory_passes_it_to_postgres(self):
        settings = SDKSettings(BACKEND="postgres", ON_RECORD_LOSS="fail")
        assert get_ingest_client(db=MagicMock(), settings=settings).on_record_loss == "fail"

    def test_init_passes_it_to_its_postgres_client(self):
        settings = SDKSettings(BACKEND="postgres", ON_RECORD_LOSS="fail", BUFFERED=False)
        client = _build_client(SimpleNamespace(backend="postgres", settings=settings))
        assert isinstance(client, ManagedLocalIngestClient)
        assert client.on_record_loss == "fail"

    def test_an_explicit_client_reads_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ROOTSIGN_ON_RECORD_LOSS", "fail")
        assert JsonlIngestClient(data_dir=tmp_path).on_record_loss == "fail"

    def test_the_cloud_spool_always_warns(self, tmp_path, monkeypatch):
        """The transport decides for a spooled record; the spool must hand it the OSError."""
        monkeypatch.setenv("ROOTSIGN_ON_RECORD_LOSS", "fail")
        client = HttpIngestClient("https://ingest.example.test/v1", "sk-x", spool_dir=str(tmp_path))
        assert client._ensure_spool().on_record_loss == "warn"

    def test_an_unknown_value_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="'warn' or 'fail'"):
            JsonlIngestClient(data_dir=tmp_path, on_record_loss="ignore")
