"""Received manifests cannot ask the checker to read outside their bundle."""

import json

import pytest

from rootsign.sdk.export import check_bundle, sha256_bytes


@pytest.mark.parametrize(
    "name",
    [
        "../sentinel.txt",
        "nested/file.json",
        "..\\sentinel.txt",
        "C:\\sentinel.txt",
        "file:stream",
        "",
        ".",
        "..",
    ],
)
def test_manifest_file_names_are_plain_components(tmp_path, name):
    directory = tmp_path / "bundle"
    directory.mkdir()
    # Owned sentinel is the only file outside the bundle used by this test.
    (tmp_path / "sentinel.txt").write_bytes(b"fixture")
    (directory / "manifest.json").write_text(
        json.dumps({"files": {name: sha256_bytes(b"fixture")}}), encoding="utf-8"
    )
    result = check_bundle(directory)
    assert not result.intact
    assert result.error and "filename" in result.error
    assert not result.verified
    assert result.manifest_hash


@pytest.mark.parametrize("files", [[], [["file", "hash"]], {"file": None}, {"file": "short"}])
def test_malformed_files_map_is_unreadable(tmp_path, files):
    (tmp_path / "manifest.json").write_text(json.dumps({"files": files}))
    result = check_bundle(tmp_path)
    assert not result.intact
    assert result.error


def test_added_directory_is_not_silently_ignored(tmp_path):
    (tmp_path / "manifest.json").write_text('{"files": {}}')
    (tmp_path / "addendum").mkdir()
    (tmp_path / "addendum" / "note.txt").write_text("extra evidence")
    result = check_bundle(tmp_path)
    assert not result.intact
    assert result.unexpected == ["addendum"]


def test_read_failure_is_reported_with_the_anchor(tmp_path, monkeypatch):
    from pathlib import Path

    manifest = {"files": {"evidence.json": sha256_bytes(b"fixture")}}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    target = tmp_path / "evidence.json"
    target.write_bytes(b"fixture")
    read_bytes = Path.read_bytes

    def refuse(path):
        if path == target:
            raise PermissionError("fixture unreadable")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    result = check_bundle(tmp_path)
    assert not result.intact
    assert result.error and "unreadable" in result.error
    assert result.manifest_hash


def test_a_symbolic_link_is_not_followed(tmp_path):
    directory = tmp_path / "bundle"
    directory.mkdir()
    outside = tmp_path / "owned-sentinel.txt"
    outside.write_bytes(b"fixture")
    try:
        (directory / "evidence.json").symlink_to(outside)
    except OSError:
        pytest.skip("creating symbolic links is not permitted on this host")
    (directory / "manifest.json").write_text(
        json.dumps({"files": {"evidence.json": sha256_bytes(b"fixture")}})
    )
    result = check_bundle(directory)
    assert not result.intact
    assert "symbolic link" in result.error
    assert not result.verified
