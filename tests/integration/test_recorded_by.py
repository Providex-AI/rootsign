"""Bundles say which RootSign recorded the session (migration 0008).

Every envelope carries `sdk_version`; the JSONL backend keeps it on every line,
and the PostgreSQL store now keeps it on the session's row. The bundle's
manifest carries it as `recorded_by`, and the report shows it beside the
source, saying it is not covered by the hash chain. A PostgreSQL session opened
before the migration has no version, and its bundle has no `recorded_by`.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text

import rootsign
from rootsign._version import SDK_VERSION
from rootsign.sdk.client import LocalIngestClient, get_ingest_client
from rootsign.sdk.config import SDKSettings
from rootsign.sdk.export import export_local, export_session
from rootsign.sdk.report import attach_reports

pytestmark = pytest.mark.integration

RECORDED_BY = f"rootsign {SDK_VERSION}"
ROW = f"{RECORDED_BY}, not covered by the hash chain"


async def _one_call(client, agent_id=None):
    async with rootsign.session(agent_id=agent_id, client=client) as ctx:

        @rootsign.trace(ingest_client=client, session_context=ctx)
        async def pay(n: int) -> str:
            return f"paid {n}"

        await pay(1)
    return ctx.session_id


async def test_postgres_keeps_the_version_and_the_bundle_shows_it(clean_db, seeded_agent):
    session_id = await _one_call(LocalIngestClient(db=clean_db), seeded_agent.agent_id)
    await clean_db.commit()

    stored = (
        await clean_db.execute(
            text("SELECT sdk_version FROM sessions WHERE session_id = :s"), {"s": session_id}
        )
    ).scalar_one()
    assert stored == SDK_VERSION

    bundle = attach_reports(await export_session(session_id, clean_db))
    assert bundle.manifest["recorded_by"] == RECORDED_BY
    assert ROW in bundle.files()["report.md"] and ROW in bundle.files()["report.html"]


async def test_a_session_from_before_the_migration_has_none(clean_db, seeded_agent):
    session_id = await _one_call(LocalIngestClient(db=clean_db), seeded_agent.agent_id)
    await clean_db.execute(
        text("UPDATE sessions SET sdk_version = NULL WHERE session_id = :s"), {"s": session_id}
    )
    await clean_db.commit()

    bundle = attach_reports(await export_session(session_id, clean_db))
    assert "recorded_by" not in bundle.manifest
    assert "Recorded by" not in bundle.files()["report.md"]


async def test_jsonl_reads_it_from_the_session_open_line(tmp_path):
    client = get_ingest_client(settings=SDKSettings(BACKEND="jsonl", DATA_DIR=str(tmp_path)))
    session_id = await _one_call(client, uuid4())

    bundle = attach_reports(export_local(client._session_path(str(session_id))))
    assert bundle.manifest["recorded_by"] == RECORDED_BY
    assert ROW in bundle.files()["report.md"]
