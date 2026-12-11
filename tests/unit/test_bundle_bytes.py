"""The exported anchor must describe actual bytes on every operating system."""

from rootsign.sdk.export import check_bundle, export_local, sha256_bytes, write_bundle
from rootsign.sdk.report import attach_reports
from tests.support.session_files import write_session_file


def test_bundle_bytes_match_manifest_and_printed_anchor(tmp_path):
    bundle = attach_reports(export_local(write_session_file(tmp_path / "src", actions=1)))
    directory = write_bundle(bundle, tmp_path / "out")

    for name, text in bundle.files().items():
        assert (directory / name).read_bytes() == text.encode("utf-8")
    assert sha256_bytes((directory / "manifest.json").read_bytes()) == bundle.manifest_hash
    assert check_bundle(directory).intact


def test_receipt_anchor_describes_the_written_bytes(tmp_path):
    from rootsign.sdk.receipt import append_attempt, sha256_file

    path, anchor = append_attempt("local-session", {"fixture": True}, tmp_path / "spool")
    assert sha256_file(path) == anchor
