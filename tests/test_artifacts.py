"""Artifact bytes and stable reference digests, independent of the current backup."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest
from support import REPO, VALID, recipe_in

from uiu import artifacts, spec
from uiu import store as stores


@pytest.mark.parametrize(
    "body",
    [
        b'{\n "settings": {\n  "accent": "a\\u0026b",\n  "scale": 1.25\n }\n}\n',
        # Unlike a float64 decoder, Python preserves integer digits above 2^53.
        b"9007199254740993\n",
    ],
)
def test_stored_format_round_trips_byte_for_byte(body):
    assert artifacts.dumps(json.loads(body)) == body


def test_committed_public_json_artifacts_round_trip_without_private_policy():
    checked = []
    for app_file in sorted((REPO / "policy/data").glob("*/app.py")):
        recipe = spec.parse(app_file).recipe
        if recipe is None or not recipe.is_private:
            continue
        path = app_file.parent / recipe.artifact
        body = path.read_bytes()
        assert artifacts.dumps(artifacts.loads(body)) == body, path
        checked.append(path)
    assert checked


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            {"a": "<&>", "b": "\u2028", "c": "é"},
            '{\n "a": "\\u003c\\u0026\\u003e",\n "b": "\\u2028",\n "c": "é"\n}\n'.encode(),
        ),
        (
            {"v": '\b\f"\\\x01\u2028<&>'},
            b'{\n "v": "\\b\\f\\"\\\\\\u0001\\u2028\\u003c\\u0026\\u003e"\n}\n',
        ),
        ({"a": {}, "b": []}, b'{\n "a": {},\n "b": []\n}\n'),
        (json.loads('"\\ud800"'), b'"\xef\xbf\xbd"\n'),
    ],
    ids=["html-and-utf8", "controls", "empty-containers", "lone-surrogate"],
)
def test_stored_encoding(value, expected):
    assert artifacts.dumps(value) == expected


FLOAT_CASES = [
    (1.0, "1"),
    (-0.0, "-0"),
    (1e-6, "0.000001"),
    (1e-5, "0.00001"),
    (-1.234e-5, "-0.00001234"),
    (1e16, "10000000000000000"),
    (-1.2345678901234567e20, "-123456789012345670000"),
    (8.049999999999999, "8.049999999999999"),
    (1e-7, "1e-7"),
    (1.5e-7, "1.5e-7"),
    (1e21, "1e+21"),
]


@pytest.mark.parametrize(("value", "text"), FLOAT_CASES)
def test_go_float_encoding(value, text):
    assert artifacts.dumps({"v": value}) == f'{{\n "v": {text}\n}}\n'.encode()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_floats_raise(value):
    with pytest.raises(ValueError):
        artifacts.dumps({"v": value})


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_numbers_go_refuses_are_not_json(literal):
    body = f'{{"a": {literal}}}'.encode()
    with pytest.raises(ValueError):
        artifacts.loads(body)
    assert artifacts.canonical(body, [], []) == body
    assert artifacts.redact(body, ["a"]) == body


def test_sort_uses_compact_go_encoding():
    # Escaping '<' to \u003c places it after 'A'.
    body = b'{"apps": [{"k": "<"}, {"k": "A"}]}'
    assert artifacts.canonical(body, [], ["apps"]) == (
        b'{\n "apps": [\n  {\n   "k": "A"\n  },\n  {\n   "k": "\\u003c"\n  }\n ]\n}\n'
    )


def test_sort_keeps_utf8_like_go():
    # An escaped é would sort before z.
    body = '{"apps": [{"name": "é"}, {"name": "z"}]}'.encode()
    assert json.loads(artifacts.canonical(body, [], ["apps"])) == {
        "apps": [{"name": "z"}, {"name": "é"}]
    }


def test_compact_form_has_no_separator_whitespace():
    assert artifacts._compact({"a": [1, {}], "b": []}) == '{"a":[1,{}],"b":[]}'


@pytest.mark.parametrize(
    ("body", "digest"),
    [
        (
            b'{"ts":5,"apps":[{"id":"b","build":4},{"id":"a"}]}',
            "0e2ec51f0c0224ad91092b4572ad42705dabbd75c1c0741e3f98fb47ae6003a8",
        ),
        (
            b'{"settings":{"scale":1.25,"accent":"a&b"}}',
            "b67bd3b0d7a13f0f0fa7d3b1cd25bd7e60793df72d294e2df76c28478c3d29b7",
        ),
    ],
)
def test_reference_digests(tmp_path, body, digest):
    recipe = recipe_in(
        tmp_path, {**VALID, "volatile": ["ts"], "sort": ["apps"], "omit": ["apps.build"]}
    )
    recipe.artifact_path().write_bytes(body)
    assert stores.artifact_digest(recipe) == digest


APP_EXPORT = (
    b'{"exportedAt": 1, "apps": ['
    b'{"id": "b", "latestVersion": "2"}, {"id": "a", "latestVersion": "1"}]}'
)
ORDERED = {"apps": [{"id": "a"}, {"id": "b"}]}
OMIT = ["exportedAt", "apps.latestVersion"]


def test_canonical_omits_fields_and_orders_by_id():
    assert artifacts.canonical(APP_EXPORT, [], ["apps"], omit=OMIT) == artifacts.dumps(ORDERED)


@pytest.mark.parametrize(
    ("body", "omit"),
    [
        (APP_EXPORT, OMIT),
        (b'{"apps": [{"id": "a", "v": 1}, {"id": "b"}]}', ["apps.v", "missing.field"]),
    ],
)
def test_normalize_omits_existing_fields_and_orders_apps(body, omit):
    assert json.loads(artifacts.normalize(body, omit, ["apps"])) == ORDERED


def test_obtainium_public_artifact_is_trimmed_and_ordered():
    app_file = REPO / "policy/data/obtainium/app.py"
    recipe = spec.parse(app_file).recipe
    assert recipe is not None and recipe.is_private
    apps = json.loads((app_file.parent / recipe.artifact).read_bytes())["apps"]
    assert apps
    ids = [app["id"] for app in apps]
    assert ids == sorted(ids)
    required = {"id", "url", "name", "author", "additionalSettings", "latestVersion", "apkUrls"}
    dropped = {
        "installedVersion",
        "changeLog",
        "releaseDate",
        "lastUpdateCheck",
        "latestVersionChangedAt",
        "otherAssetUrls",
        "apkSizeBytes",
    }
    for app in apps:
        assert required <= set(app)
        assert not dropped.intersection(app)


def test_canonical_masks_volatile_and_orders_lists():
    body = b'{"ts": 5, "apps": [{"id": "b"}, {"id": "a"}]}'
    assert artifacts.canonical(body, ["ts"], ["apps"]) == artifacts.dumps(
        {"ts": "<volatile>", **ORDERED}
    )


def test_volatile_walks_lists():
    body = b'{"apps": [{"check": 1}, {"check": 2}]}'
    got = json.loads(artifacts.canonical(body, ["apps.check"], []))
    assert got == {"apps": [{"check": "<volatile>"}, {"check": "<volatile>"}]}


def test_volatile_does_not_create_a_missing_field():
    body = b'{"a": 1}'
    assert json.loads(artifacts.canonical(body, ["b.c"], [])) == {"a": 1}


def test_redact_zeroes_each_type():
    body = json.dumps({"s": "x", "i": 3, "b": True, "l": [1], "d": {"k": 1}}).encode()
    got = json.loads(artifacts.redact(body, ["s", "i", "b", "l", "d"]))
    assert got == {"s": "", "i": 0, "b": False, "l": [], "d": {}}


@pytest.mark.parametrize(
    ("body", "sort"),
    [
        (b"not json at all", []),
        (b"PK\x03\x04 not really a zip", []),
        (b"PK\x05\x06 barely anything", ["a.b"]),
    ],
)
def test_non_json_and_invalid_archives_are_unchanged(body, sort):
    assert artifacts.canonical(body, ["a"], sort) == body


def test_diff_masks_and_reports():
    def masked(ts, keep):
        return artifacts.canonical(artifacts.dumps({"ts": ts, "keep": keep}), ["ts"], [])

    old = masked(1, "a")
    assert old == masked(2, "a")
    text = artifacts.diff(old, masked(2, "b"), "demo.json")
    assert '- "keep": "a"' in text
    assert '+ "keep": "b"' in text


def test_binary_diff_is_a_note():
    text = artifacts.diff(b"\xff\xfe", b"\xff\xfd", "demo.bin")
    assert text.startswith("binary artifacts differ:")


def make_zip(
    members: list[tuple[str, bytes]], date_time: tuple[int, int, int, int, int, int]
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members:
            info = zipfile.ZipInfo(name, date_time=date_time)
            archive.writestr(info, data)
    return buffer.getvalue()


ZIP_MEMBERS = [("app/settings.json", b'{"a": 1}'), ("app/notes.txt", b"one\n")]
ZIP_DATE = (2020, 1, 1, 0, 0, 0)


@pytest.fixture
def equivalent_zip_forms():
    old = make_zip(ZIP_MEMBERS, ZIP_DATE)
    new = make_zip(list(reversed(ZIP_MEMBERS)), (2024, 6, 2, 3, 4, 6))
    assert old != new
    return artifacts.canonical(old, [], []), artifacts.canonical(new, [], [])


def test_zip_member_order_and_timestamps_are_not_drift(equivalent_zip_forms):
    old, new = equivalent_zip_forms
    assert old == new


def test_zip_digest_is_stable_across_equivalent_archives(equivalent_zip_forms):
    old, new = equivalent_zip_forms
    assert artifacts.digest(old) == artifacts.digest(new)


@pytest.mark.parametrize(
    ("members", "name"),
    [
        ([("app/settings.json", b'{"a": 2}'), ("app/notes.txt", b"one\n")], "app/settings.json"),
        ([("app/settings.json", b'{"a": 1}'), ("app/extra.bin", b"x")], "app/extra.bin"),
    ],
)
def test_zip_content_change_names_the_member(members, name):
    old = make_zip(ZIP_MEMBERS, ZIP_DATE)
    new = make_zip(members, ZIP_DATE)
    old_form = artifacts.canonical(old, [], [])
    new_form = artifacts.canonical(new, [], [])
    assert old_form != new_form
    text = artifacts.diff(old_form, new_form, "demo.zip")
    assert f"-{name} " in text or f"+{name} " in text


def test_zip_canonical_form_is_one_line_per_member():
    body = make_zip(ZIP_MEMBERS, ZIP_DATE)
    lines = artifacts.canonical(body, ["ignored"], ["ignored"]).decode().splitlines()
    assert lines[0] == "zip"
    assert [line.split()[0] for line in lines[1:]] == ["app/notes.txt", "app/settings.json"]
    for line in lines[1:]:
        name, size, sha = line.split()
        assert size == str(len(dict(ZIP_MEMBERS)[name]))
        assert sha == hashlib.sha256(dict(ZIP_MEMBERS)[name]).hexdigest()
