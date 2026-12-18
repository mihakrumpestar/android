"""Snapshots: the timestamped JSON files under .state that make a run undoable."""

import json
import re

import pytest

from androidctl import snapshots
from androidctl.snapshots import SnapshotEntry, SnapshotError, State

JANUARY = ("20260101T000000Z", "2026-01-01T00:00:00Z")
FEBRUARY = ("20260202T000000Z", "2026-02-02T00:00:00Z")


def test_a_package_snapshot_round_trips_in_the_go_shape(tmp_path):
    path = snapshots.write_package_snapshot(tmp_path, "SERIAL", {"b": "disabled", "a": "enabled"})
    body = path.read_bytes()

    assert re.fullmatch(r"\d{8}T\d{6}Z-SERIAL\.json", path.name)
    assert body.startswith(b'{\n "created": "20')
    assert b'"created"' in body and body.endswith(b"\n")
    # One-space indent, keys sorted, no spaces before the colon.
    assert (
        b'\n "packages": {\n  "a": "enabled",\n  "b": "disabled"\n },\n "serial": "SERIAL"\n}\n'
        in body
    )

    snapshot = snapshots.read_package_snapshot(path)
    assert snapshot.serial == "SERIAL"
    assert snapshot.packages == {"a": "enabled", "b": "disabled"}
    assert snapshot.enabled_in() == ["a"]
    assert snapshot.summary(path) == f"snapshot {path.name} ({snapshot.created})"


def test_the_newest_snapshot_is_the_last_name(tmp_path, monkeypatch):
    stamps = iter([JANUARY, FEBRUARY])
    monkeypatch.setattr(snapshots, "stamp", lambda: next(stamps))
    older = snapshots.write_package_snapshot(tmp_path, "SERIAL", {})
    newer = snapshots.write_package_snapshot(tmp_path, "SERIAL", {})

    assert snapshots.newest_package_snapshot(tmp_path, "SERIAL") == newer
    assert older.name < newer.name


def test_same_second_snapshots_preserve_history_and_sort_in_write_order(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, "stamp", lambda: JANUARY)
    packages, profiles = [], []
    for i in range(12):
        packages.append(snapshots.write_package_snapshot(tmp_path, "SERIAL", {str(i): "enabled"}))
        value = SnapshotEntry(State.EXPLICIT, str(i))
        profiles.append(snapshots.write_profile_snapshot(tmp_path, "SERIAL", {"system/a": value}))

    assert snapshots.newest_package_snapshot(tmp_path, "SERIAL") == packages[-1]
    assert snapshots.newest_file(tmp_path / "profile", "SERIAL") == profiles[-1]
    for i, (package, profile) in enumerate(zip(packages, profiles, strict=True)):
        assert snapshots.read_package_snapshot(package).enabled_in() == [str(i)]
        assert snapshots.read_profile_snapshot(profile).before()["system/a"].value == str(i)


def test_no_snapshot_for_the_serial_says_so(tmp_path):
    with pytest.raises(SnapshotError, match="no snapshots for SERIAL"):
        snapshots.newest_package_snapshot(tmp_path, "SERIAL")


@pytest.mark.parametrize(
    "body, reason",
    [
        (None, "reading"),
        ("{", "parsing"),
        ('{"created": "x", "serial": "Y", "entries": {}}', "not a package snapshot"),
        ('{"created": "x", "serial": "S", "packages": {"com.a": 1}}', "not a package snapshot"),
        (
            '{"created": "x", "serial": "S", "packages": {"com.a": "gone"}}',
            "not a package snapshot",
        ),
    ],
)
def test_unreadable_or_invalid_package_snapshot(tmp_path, body, reason):
    path = tmp_path / "bad.json"
    if body is not None:
        path.write_text(body)
    with pytest.raises(SnapshotError, match=reason):
        snapshots.read_package_snapshot(path)


def test_a_legacy_profile_snapshot_values_shape_is_readable(tmp_path):
    path = tmp_path / "legacy.json"
    path.write_text(
        '{"created": "2026-01-01T00:00:00Z", "serial": "SERIAL", '
        '"values": {"system/a": "1", "system/b": null}}'
    )
    before = snapshots.read_profile_snapshot(path).before()

    assert before["system/a"].state is State.EXPLICIT
    assert before["system/a"].value == "1"
    assert before["system/b"].state is State.UNSET
    assert before["system/b"].value == ""


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({}, "not a profile snapshot"),
        ({"entries": {"system/a": {"state": "maybe", "value": "1"}}}, "maybe"),
        ({"entries": {"system/a": {"state": "explicit", "value": 1}}}, "not a string"),
        ({"entries": ["junk"], "values": {"a": "1"}}, "entries is not an object"),
    ],
)
def test_invalid_profile_snapshot(tmp_path, fields, reason):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"created": "x", "serial": "S", **fields}))
    with pytest.raises(SnapshotError, match=reason):
        snapshots.read_profile_snapshot(path)


def test_a_profile_entry_without_a_state_reads_as_unset(tmp_path):
    path = tmp_path / "s.json"
    path.write_text('{"created": "x", "serial": "S", "entries": {"system/a": {"value": "1"}}}')
    entry = snapshots.read_profile_snapshot(path).before()["system/a"]
    assert entry.state is State.UNSET
    assert entry.value == "1"


def test_an_unwritable_state_directory_is_a_snapshot_error(tmp_path):
    blocked = tmp_path / "profile"
    blocked.write_text("not a directory")
    entries = {"system/a": SnapshotEntry(State.UNSET)}
    with pytest.raises(SnapshotError, match="creating"):
        snapshots.write_profile_snapshot(tmp_path, "SERIAL", entries)
