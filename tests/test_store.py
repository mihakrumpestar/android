"""Discover apps and keep public, private and undo files separate."""

from __future__ import annotations

import hashlib
import stat
from datetime import datetime
from pathlib import Path

import pytest
from support import ENVELOPE, VALID, app_file, recipe_in

from uiu import artifacts, spec, split
from uiu import store as stores
from uiu.store import Store, StoreError, write_new_file
from uiu.vault import Vault, VaultError

PACKAGE = "com.example.demo"


def write_app(directory, mapping=None):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "app.py").write_text(app_file(mapping))


def make_tree(root, *, private: bool = False) -> Store:
    apps, secrets = root / "apps", root / "secrets"
    secrets.mkdir()
    recipe = dict(VALID)
    if private:
        (secrets / "demo").mkdir()
        (secrets / "demo" / "private.json").write_text('["token"]')
        recipe["private"] = "private.json"
    write_app(apps / "demo", recipe)
    return Store(apps=apps, secrets=secrets, state=root / "state")


@pytest.fixture
def store(tmp_path):
    return make_tree(tmp_path)


@pytest.fixture
def demo(store):
    return store.load(PACKAGE)


def only_app(store):
    apps, errors = store.all()
    assert errors == []
    assert [app.name for app in apps] == ["demo"]
    return apps[0]


@pytest.mark.parametrize(("private", "tree"), [(False, "secrets"), (True, "apps")])
def test_artifact_location(tmp_path, private, tree):
    recipe = only_app(make_tree(tmp_path, private=private)).recipe
    assert recipe is not None
    assert recipe.blob_dir == tmp_path / tree / "demo"
    assert recipe.data_dir == tmp_path / "secrets" / "demo"
    if private:
        assert recipe.private_path() == tmp_path / "secrets" / "demo" / "demo.private.json"


def test_an_app_file_in_the_private_tree_is_discovered(store, tmp_path):
    directory = tmp_path / "secrets" / "hidden"
    write_app(directory, {**VALID, "package": "com.example.hidden"})
    apps, errors = store.all()
    assert errors == []
    assert [app.name for app in apps] == ["demo", "hidden"]
    hidden = store.load("com.example.hidden")
    assert hidden.recipe is not None
    assert hidden.recipe.dir == directory
    assert hidden.recipe.data_dir == directory


def test_the_same_app_folder_in_both_trees_is_refused(store, tmp_path):
    write_app(tmp_path / "secrets" / "demo")
    with pytest.raises(StoreError, match="exists in both trees"):
        store.all()


def test_the_store_attaches_a_vault_covering_the_export_root(tmp_path):
    store = make_tree(tmp_path, private=True)
    recipe = store.load(PACKAGE).recipe
    assert recipe is not None
    assert recipe.vault is not None
    assert recipe.vault.covers(recipe.private_path())
    assert not recipe.vault.covers(tmp_path / "apps" / "demo" / "app.py")


def test_a_temporary_data_dir_stays_outside_the_vault(tmp_path, demo):
    recipe = demo.recipe
    assert recipe is not None
    temp = recipe.with_data_dir(tmp_path / "temp")
    assert temp.vault is recipe.vault
    assert temp.vault is not None
    assert not temp.vault.covers(temp.artifact_path())


def test_load_finds_a_recipe_by_package(demo):
    assert demo.name == "demo"
    assert demo.recipe is not None


@pytest.mark.parametrize(
    ("package", "error"),
    [
        ("com.example.other", "no app file declares package"),
        ("../demo", "not a package name"),
        ("..", "not a package name"),
    ],
)
def test_load_refuses_unknown_packages_and_traversal(store, package, error):
    with pytest.raises(StoreError, match=error):
        store.load(package)


def test_listing_does_not_read_the_private_selectors(tmp_path, monkeypatch):
    store = make_tree(tmp_path, private=True)
    (tmp_path / "secrets" / "demo" / "private.json").write_bytes(ENVELOPE)

    def refuse(*_args):
        raise AssertionError("listing must not resolve the age key or run sops")

    def no_key(root: Path, **_options: object) -> Vault:
        return Vault(root, identity=refuse, run=refuse)

    monkeypatch.setattr(stores.vault, "Vault", no_key)
    recipe = only_app(store).recipe
    assert recipe is not None
    assert recipe.private_file == "private.json"
    assert recipe.private == []
    with pytest.raises(VaultError, match="secretspec set SOPS_AGE_KEY"):
        store.load(PACKAGE)


def test_two_app_files_for_one_package_are_refused(store, tmp_path):
    write_app(tmp_path / "apps" / "copy")
    with pytest.raises(StoreError, match="more than one app file"):
        store.load(PACKAGE)


def test_an_app_with_no_walk_lists_as_policy_only(store, tmp_path):
    write_app(tmp_path / "apps" / "demo", {"package": PACKAGE})
    (tmp_path / "secrets" / "demo").mkdir()
    app = only_app(store)
    assert app.recipe is None
    assert store.state_of(app) == "policy only"
    with pytest.raises(StoreError, match="has no screen walk"):
        store.undo_path(app)


@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.parametrize(
    ("apps", "secrets", "error"),
    [
        ("apps", "apps/secrets", "inside the policy tree"),
        ("repo/policy/data", "repo", "contains the policy tree"),
    ],
)
def test_overlapping_export_and_policy_roots_are_refused(tmp_path, apps, secrets, error, exists):
    if exists:
        (tmp_path / apps).mkdir(parents=True)
    store = Store(apps=tmp_path / apps, secrets=tmp_path / secrets, state=tmp_path / "state")
    with pytest.raises(StoreError, match=error):
        store.data_root()


def test_missing_secrets_tree_says_how_to_fix_it(tmp_path):
    store = Store(apps=tmp_path / "apps", secrets=tmp_path / "secrets", state=tmp_path / "state")
    write_app(tmp_path / "apps" / "demo")
    with pytest.raises(StoreError, match="clone the secrets repository"):
        store.load(PACKAGE)


def test_state_of_reports_the_private_half(tmp_path):
    store = make_tree(tmp_path, private=True)
    app = store.load(PACKAGE)
    recipe = app.recipe
    assert recipe is not None
    assert store.state_of(app) == "missing no private half"
    recipe.artifact_path().write_bytes(b"{}")
    assert store.state_of(app) == "stored no private half"
    recipe.private_path().write_bytes(ENVELOPE)
    assert store.state_of(app) == "stored +private"


@pytest.mark.parametrize(("body", "state"), [(b"{}", "stored plaintext"), (ENVELOPE, "stored")])
def test_state_of_checks_artifact_encryption(store, demo, body, state):
    recipe = demo.recipe
    assert recipe is not None
    recipe.artifact_path().parent.mkdir(parents=True, exist_ok=True)
    recipe.artifact_path().write_bytes(body)
    assert store.state_of(demo) == state


@pytest.mark.parametrize(
    ("stored", "state"),
    [(True, "stored plaintext +private"), (False, "missing plaintext +private")],
)
def test_state_of_marks_a_plaintext_private_half(tmp_path, stored, state):
    store = make_tree(tmp_path, private=True)
    app = store.load(PACKAGE)
    recipe = app.recipe
    assert recipe is not None
    if stored:
        recipe.artifact_path().write_bytes(b"{}")
    recipe.private_path().write_bytes(b"{}\n")
    assert store.state_of(app) == state


def test_undo_path_is_keyed_on_the_package_id(store, demo, tmp_path):
    path = store.undo_path(demo)
    assert path.parent == tmp_path / "state" / "ui" / PACKAGE
    assert path.name.endswith("-pre-restore.json")


def test_undo_copy_is_new_and_owner_only(tmp_path):
    target = tmp_path / "undo.json"
    write_new_file(target, b"{}")

    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    with pytest.raises(StoreError, match="already exists"):
        write_new_file(target, b"{}")


@pytest.mark.parametrize("options", [{}, {"secrets": ""}])
def test_missing_or_empty_secrets_flag_falls_back_to_the_env(tmp_path, monkeypatch, options):
    monkeypatch.setenv("ANDROID_SECRETS_DIR", str(tmp_path / "from-env"))
    assert Store(apps=tmp_path / "apps", **options).secrets == tmp_path / "from-env"


def test_parse_sets_the_folder_name(tmp_path):
    directory = tmp_path / "apps" / "demo"
    write_app(directory)
    app = spec.parse(directory / "app.py")
    assert app.name == "demo"
    assert app.dir == directory


@pytest.fixture
def recipe(tmp_path):
    return recipe_in(tmp_path, {**VALID, "private": ["settings.token"]})


PUBLIC = artifacts.dumps({"settings": {"token": "", "keep": 1}})
PRIVATE = artifacts.dumps({"settings": {"token": "secret"}})


def test_state_digest_includes_the_private_half(tmp_path, recipe):
    (tmp_path / "demo.json").write_bytes(PUBLIC)
    overlay = tmp_path / "demo.private.json"
    overlay.write_bytes(PRIVATE)
    before = stores.state_digest(recipe)
    overlay.write_bytes(artifacts.dumps({"settings": {"token": "changed"}}))
    assert stores.state_digest(recipe) != before


def test_digests_read_the_stored_halves_through_the_vault(tmp_path, recipe):
    (tmp_path / "demo.json").write_bytes(ENVELOPE)
    (tmp_path / "demo.private.json").write_bytes(ENVELOPE)

    def run(argv, body):
        return PRIVATE if str(argv[-1]).endswith(".private.json") else PUBLIC

    def digest(body):
        return hashlib.sha256(artifacts.canonical(body, [], [])).hexdigest()

    recipe.vault = Vault(tmp_path, identity=lambda: "AGE-SECRET-KEY-1", run=run)
    merged = split.merge_export(PUBLIC, PRIVATE, recipe.private)
    assert stores.artifact_digest(recipe) == digest(PUBLIC)
    assert stores.state_digest(recipe) == digest(merged)


def test_state_digest_refuses_a_missing_private_half(tmp_path, recipe):
    (tmp_path / "demo.json").write_bytes(artifacts.dumps({"settings": {"token": ""}}))
    with pytest.raises(StoreError, match="private half"):
        stores.state_digest(recipe)


def test_a_state_root_inside_the_app_tree_is_refused(store, demo, tmp_path):
    store.state = tmp_path / "apps" / "undo"
    with pytest.raises(StoreError, match="inside the policy tree"):
        store.undo_path(demo)


def test_undo_directory_cannot_redirect_plaintext_to_the_app_tree(store, demo, tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "ui").symlink_to(tmp_path / "apps")
    with pytest.raises(StoreError, match="outside the state root"):
        store.undo_path(demo)


def test_a_state_root_inside_the_private_tree_is_refused(store, tmp_path):
    store.state = tmp_path / "secrets" / ".state"

    with pytest.raises(StoreError, match="inside the private tree.*plaintext"):
        store.state_root()


def test_a_state_root_containing_the_private_tree_is_refused(tmp_path):
    apps = tmp_path / "apps"
    apps.mkdir()
    store = Store(apps=apps, secrets=tmp_path / "work" / "secrets", state=tmp_path / "work")

    with pytest.raises(StoreError, match="contains the private tree.*plaintext"):
        store.state_root()


def test_a_state_root_beside_the_private_tree_is_fine(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = Store(apps=tmp_path / "apps", secrets=tmp_path / "secrets")
    assert store.state_root() == Path(".state").resolve()

    store.state = tmp_path / ".state"
    assert store.state_root() == tmp_path / ".state"


def test_two_undo_copies_in_one_second_do_not_collide(store, demo, monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(stores, "datetime", Frozen)
    first = store.undo_path(demo)
    write_new_file(first, b"{}")
    second = store.undo_path(demo)

    assert second != first
    assert second.name.endswith("-pre-restore-1.json")


def test_an_app_file_that_is_not_utf8_is_reported_beside_the_good_ones(store, tmp_path):
    broken = tmp_path / "apps" / "broken"
    broken.mkdir()
    (broken / "app.py").write_bytes(b'APP = "\xff"')

    apps, errors = store.all()

    assert [app.name for app in apps] == ["demo"]
    assert len(errors) == 1
    assert "not UTF-8" in str(errors[0])
