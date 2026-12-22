"""Offline evidence corruption must produce a verdict, not a traceback."""

import json

import pytest
from typer.testing import CliRunner

from rootsign.hashing import compute_action_self_hash
from rootsign.sdk.chain import verify_session_local
from rootsign.sdk.cli import app
from rootsign.verdict import Verdict
from tests.support.session_files import write_session_file


@pytest.mark.parametrize("value", [None, [], 7, "text", True])
def test_non_object_record_is_tampered(tmp_path, value):
    path = tmp_path / "bad.jsonl"
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")
    result = verify_session_local(str(path))
    assert result.verdict is Verdict.TAMPERED
    assert "line 1" in result.error
    assert "object" in result.error
    cli = CliRunner().invoke(app, ["verify", "--local", str(path), "--verbose"])
    assert cli.exit_code == 1
    assert "TAMPERED" in cli.output


@pytest.mark.parametrize("sequence", [None, True, "1", 1.5, 0, -1])
def test_invalid_sequence_cannot_verify_even_if_rehashed(tmp_path, sequence):
    path = write_session_file(tmp_path, actions=1)
    action = next(
        json.loads(line)
        for line in path.read_text().splitlines()
        if json.loads(line).get("event_type") == "ACTION_RECORD"
    )
    action["sequence_number"] = sequence
    action["self_hash"] = compute_action_self_hash(action)
    path.write_text(json.dumps(action) + "\n", encoding="utf-8")
    result = verify_session_local(str(path))
    assert result.verdict is Verdict.TAMPERED
    assert "sequence_number" in result.error


def test_missing_sequence_is_a_verdict(tmp_path):
    path = tmp_path / "missing.jsonl"
    path.write_text('{"session_id":"fixture"}\n', encoding="utf-8")
    result = verify_session_local(str(path))
    assert result.verdict is Verdict.TAMPERED
    assert "sequence_number" in result.error


@pytest.mark.parametrize(
    "event", ["SESSION_OPEN", "SESSION_CLOSE", "DECISION_RECORD", "APPROVAL_RECORD"]
)
def test_non_object_event_payload_is_tampered(tmp_path, event):
    path = tmp_path / "payload.jsonl"
    path.write_text(json.dumps({"event_type": event, "payload": ["corrupt"]}) + "\n")
    result = verify_session_local(str(path))
    assert result.verdict is Verdict.TAMPERED
    assert "payload" in result.error


def test_export_keeps_usable_evidence_without_claiming_it_was_verified(tmp_path):
    from rootsign.sdk.export import export_local

    path = write_session_file(tmp_path, actions=1)
    path.write_bytes(path.read_bytes() + b"null\n")
    bundle = export_local(path)
    assert bundle.verification["verdict"] == "TAMPERED"
    assert len(bundle.verification["records"]) == 1
    assert bundle.verification["records"][0]["chain_status"] == "unverified"


def test_malformed_seal_is_a_verdict(tmp_path):
    path = write_session_file(tmp_path, actions=1)
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records[-1]["payload"]["seal"] = ["corrupt"]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    result = verify_session_local(str(path))
    assert result.verdict is Verdict.TAMPERED
    assert "seal" in result.error


def test_legacy_actions_and_future_annotations_remain_readable(tmp_path):
    path = write_session_file(tmp_path, actions=1)
    records = [json.loads(line) for line in path.read_text().splitlines()]
    action = next(r for r in records if r.get("event_type") == "ACTION_RECORD")
    del action["event_type"]
    path.write_text(json.dumps(action) + '\n{"event_type":"FUTURE_ANNOTATION"}\n')
    assert verify_session_local(str(path)).valid


def _statuses(path):
    from rootsign.sdk.export import export_local

    verification = export_local(path).verification
    return verification["verdict"], [r["chain_status"] for r in verification["records"]]


def test_a_mid_session_spool_file_still_exports_verified_records(tmp_path):
    """INCOMPLETE because of the seal, not the chain: every record was walked."""
    path = write_session_file(tmp_path, actions=3)
    lines = path.read_text().splitlines()
    path.write_text("\n".join(ln for ln in lines if "SESSION_OPEN" not in ln) + "\n")
    assert _statuses(path) == ("INCOMPLETE", ["verified"] * 3)


@pytest.mark.parametrize("bad_line", ["null", '{"event_type":'])
@pytest.mark.parametrize("at_end", [True, False])
def test_records_are_unverified_when_the_walk_never_started(tmp_path, bad_line, at_end):
    path = write_session_file(tmp_path, actions=2)
    lines = path.read_text().splitlines()
    lines.insert(len(lines) if at_end else 1, bad_line)
    path.write_text("\n".join(lines) + "\n")

    assert not verify_session_local(str(path)).chain_walked
    assert _statuses(path) == ("TAMPERED", ["unverified"] * 2)


def test_a_failed_seal_does_not_unverify_a_walked_chain(tmp_path):
    path = write_session_file(tmp_path, actions=2)
    path.write_text(path.read_text().replace("quarterly run", "edited run"))
    result = verify_session_local(str(path))
    assert result.seal_failed and result.chain_walked
    assert _statuses(path) == ("TAMPERED", ["verified"] * 2)
