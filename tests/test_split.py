"""Splitting one export into the committable half and the private overlay."""

from __future__ import annotations

import json

import pytest

from uiu import artifacts
from uiu.split import SplitError, merge_export, parse_selection, split_export

BANK = "apps[id=bank]"
DUPLICATES = b'{"apps":[{"id":"bank","name":"one"},{"id":"bank","name":"two"}]}'


@pytest.mark.parametrize(
    ("field", "path", "key", "value"),
    [
        ("token", ("token",), None, None),
        ("data.location.value", ("data", "location", "value"), None, None),
        ("apps[id=com.bank]", ("apps",), "id", "com.bank"),
        ("data.apps[package=com.bank]", ("data", "apps"), "package", "com.bank"),
    ],
)
def test_selection(field, path, key, value):
    chosen = parse_selection(field)
    assert chosen.path == path
    assert chosen.key == key
    assert chosen.value == value


@pytest.mark.parametrize("field", ["apps[id]", "apps[=x]", "apps[id=]", "apps[id=x", "apps[id=x]y"])
def test_selection_rejects_malformed(field):
    with pytest.raises(SplitError):
        parse_selection(field)


@pytest.mark.parametrize(
    ("field", "original", "public", "private"),
    [
        ("token", {"token": "secret", "keep": 1}, {"token": "", "keep": 1}, {"token": "secret"}),
        (
            BANK,
            {"apps": [{"id": "a", "name": "A"}, {"id": "bank", "name": "B"}]},
            {"apps": [{"id": "a", "name": "A"}]},
            {"apps": [{"id": "bank", "name": "B"}]},
        ),
    ],
)
def test_split_zeroes_fields_or_lifts_whole_entries(field, original, public, private):
    result = split_export(artifacts.dumps(original), [field])
    assert json.loads(result.public) == public
    assert json.loads(result.private) == private


def test_a_zero_value_stays_out_of_the_overlay():
    body = artifacts.dumps({"token": "", "keep": 1})
    assert split_export(body, ["token"]).private == b"{}\n"


def test_several_identity_selectors_share_the_overlay_list():
    body = artifacts.dumps({"apps": [{"id": "a"}, {"id": "b"}, {"id": "c"}]})
    result = split_export(body, ["apps[id=a]", "apps[id=c]"])
    assert [item["id"] for item in json.loads(result.private)["apps"]] == ["a", "c"]


@pytest.mark.parametrize(
    ("data", "selector", "error"),
    [
        ({"apps": [{"id": "a"}]}, BANK, "matches nothing"),
        ({"apps": "not a list"}, "apps[id=a]", "names a value"),
        ({"apps": [{"token": "t1"}, {"token": "t2"}]}, "apps.token", "cannot cross a list"),
        ({"groups": [{"apps": [{"id": "x"}, {"id": "y"}]}]}, "groups.apps[id=x]", "crosses a list"),
    ],
)
def test_split_rejects_invalid_selection(data, selector, error):
    with pytest.raises(SplitError, match=error):
        split_export(artifacts.dumps(data), [selector])


@pytest.mark.parametrize("body", [b"{}", b'{"apps":[]}', b'{"apps":[{"id":"other"}]}'])
def test_comparison_can_report_a_missing_identity_without_inventing_it(body):
    result = split_export(body, [BANK], allow_missing=True)
    assert result.missing_private == (BANK,)
    assert json.loads(result.public) == json.loads(body)
    assert json.loads(result.private) == {}


@pytest.mark.parametrize("allow_missing", [True, False])
def test_split_rejects_duplicate_selected_identities(allow_missing):
    with pytest.raises(SplitError, match="duplicate"):
        split_export(DUPLICATES, [BANK], allow_missing=allow_missing)


@pytest.mark.parametrize("side", ["public", "private"])
def test_merge_refuses_duplicate_identities_in_either_half(side):
    pair = {"public": b'{"apps":[]}', "private": b'{"apps":[{"id":"bank"}]}'}
    pair[side] = DUPLICATES
    with pytest.raises(SplitError, match="duplicate"):
        merge_export(pair["public"], pair["private"], [BANK])


def test_non_json_artifact_is_an_error():
    with pytest.raises(artifacts.ArtifactError):
        split_export(b"\x00", ["a"])


def test_merge_puts_values_and_entries_back():
    public = artifacts.dumps({"token": "", "apps": [{"id": "a"}]})
    private = artifacts.dumps({"token": "secret", "apps": [{"id": "bank"}]})
    merged = json.loads(merge_export(public, private, ["token", BANK]))
    assert merged == {"token": "secret", "apps": [{"id": "a"}, {"id": "bank"}]}


def test_merge_replaces_an_entry_already_present():
    public = artifacts.dumps({"apps": [{"id": "bank", "name": "old"}]})
    private = artifacts.dumps({"apps": [{"id": "bank", "name": "new"}]})
    merged = json.loads(merge_export(public, private, [BANK]))
    assert merged == {"apps": [{"id": "bank", "name": "new"}]}


@pytest.mark.parametrize(
    ("data", "field"),
    [({"apps": [{"id": "a"}]}, BANK), ({"settings": {"token": "live"}}, "settings.token")],
)
def test_merge_requires_selected_entries_and_nonzero_values(data, field):
    with pytest.raises(SplitError, match="needs the private overlay"):
        merge_export(artifacts.dumps(data), b"{}\n", [field])


def test_round_trip_is_lossless():
    body = artifacts.dumps(
        {
            "data": {"location": {"value": "somewhere"}},
            "apps": [{"id": "a"}, {"id": "bank", "name": "B"}],
        }
    )
    fields = ["data.location.value", BANK]
    result = split_export(body, fields)
    assert merge_export(result.public, result.private, fields) == body


def test_unmatched_plain_path_is_reported_not_fatal():
    result = split_export(artifacts.dumps({"keep": 1}), ["data.location.value"])
    assert result.unmatched == ("data.location.value",)
    assert json.loads(result.public) == {"keep": 1}


def test_merge_allows_a_zero_value_the_overlay_lacks():
    public = artifacts.dumps({"settings": {"token": ""}})
    assert merge_export(public, b"{}\n", ["settings.token"]) == public
