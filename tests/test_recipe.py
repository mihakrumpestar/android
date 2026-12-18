"""Committed walks, probe actions and recipe validation."""

import json
import subprocess
from fnmatch import fnmatchcase

import pytest
from support import ENVELOPE, REPO, VALID, FakeDevice, recipe_from, xml_node, xml_screen

from uiu import artifacts, runner, spec
from uiu.dsl import if_absent, push, scroll, tap, wait
from uiu.recipe import APP_FILE, RecipeError, Selector, load_private, validate_step
from uiu.vault import Vault


@pytest.mark.parametrize("name", ["obtainium", "yamlauncher", "shizucallrecorder"])
def test_committed_walk(name):
    app = spec.parse(REPO / "policy/data" / name / APP_FILE)
    assert app.name == name
    assert app.package
    assert app.recipe is not None


@pytest.fixture
def obtainium():
    recipe = spec.parse(REPO / "policy/data/obtainium" / APP_FILE).recipe
    assert recipe is not None
    return recipe


def test_obtainium_backup_pulls_manual_exports_only(obtainium):
    step = obtainium.backup[-1]
    assert step.kind == "pull" and step.newest
    name = "obtainium-export-2026-11-22T21-03-04"
    stem = f"/sdcard/uiu-backup-tmp/obtainium/{name}"
    assert fnmatchcase(f"{stem}.123.json", step.source)
    assert fnmatchcase(f"{stem}.123456.json", step.source)
    assert not fnmatchcase(f"{stem}.123456-auto.json", step.source)
    assert not fnmatchcase(f"/sdcard/Download/uiu-obtainium/{name}.123.json", step.source)
    assert not fnmatchcase(f"/sdcard/phone-sync/configs/{name}.123.json", step.source)


LOCAL = ("uiu-backup-tmp%2Fobtainium", "3", "3")
OLD = ("Download%2Fuiu-obtainium", "3", "3")
SYNCED = ("phone-sync%2Fconfigs", "3", "3")


@pytest.mark.parametrize(
    "trees, expected",
    [
        ([LOCAL], 0),
        ([SYNCED], 1),
        ([LOCAL, SYNCED], 1),
        ([LOCAL, (SYNCED[0], "1", "1")], 0),
        ([LOCAL, (SYNCED[0], "3", "1")], 1),
        ([OLD], 1),
        ([LOCAL, OLD], 1),
        ([LOCAL, (OLD[0], "1", "1")], 0),
        ([("uiu-backup-tmp%2Fobtainium-copy", "3", "3")], 1),
        ([(LOCAL[0], "3", "1")], 1),
        ([], 1),
    ],
)
def test_obtainium_backup_checks_its_local_tree_before_tapping(obtainium, trees, expected):
    step = obtainium.expand().backup[0]
    assert step.kind == "shell"
    grants = "\n".join(
        f"    UriPermission{{1 content://com.android.externalstorage.documents/tree/"
        f"primary%3A{tree} [user 0]}}:\n"
        f"      targetUserId=0 sourcePkg=com.android.externalstorage targetPkg={obtainium.package}\n"
        f"      mode=0x{mode} owned=0x0 global=0x0 persistable=0x3 persisted=0x{persisted}"
        for tree, mode, persisted in trees
    )
    stub = 'dump=$1; dumpsys() { printf "%s\\n" "$dump"; }; '
    result = subprocess.run(
        ["sh", "-c", stub + step.command, "sh", grants], capture_output=True, text=True, check=False
    )
    assert result.returncode == expected, result.stdout + result.stderr


EXPORT_SWITCHES = ("Automatically export on changes", "Export installed apps only")


@pytest.mark.parametrize("enabled", [None, *EXPORT_SWITCHES])
def test_obtainium_only_exports_when_both_switches_are_off(obtainium, enabled):
    button = "android.widget.Button"
    start = obtainium.backup.index(tap(desc="Import/export", class_name=button)) + 1
    end = obtainium.backup.index(tap(desc="Obtainium export", class_name=button)) + 1
    steps = obtainium.backup[start:end]
    switches = [
        xml_node(
            desc=desc,
            cls="android.widget.Switch",
            checkable=True,
            checked=desc == enabled,
            bounds=f"[0,{row * 100},100,{(row + 1) * 100}]",
        )
        for row, desc in enumerate(EXPORT_SWITCHES, start=2)
    ]
    device = FakeDevice(
        xml_screen(
            xml_node(desc="Obtainium export", cls=button, clickable=True),
            xml_node(text="All", bounds="[0,100,100,200]"),
            *switches,
        )
    )
    if enabled is None:
        runner.run(device, obtainium, steps)
        assert device.taps == [(50, 50)]
    else:
        with pytest.raises(runner.StepError, match="want false"):
            runner.run(device, obtainium, steps)
        assert device.taps == []


def test_obtainium_backup_omits_device_export_directory(obtainium):
    export = '{"settings": {"exportDir": "/sdcard/uiu-backup-tmp/obtainium", "theme": "system"}}'
    assert json.loads(artifacts.normalize(export, obtainium.omit, obtainium.sort)) == {
        "settings": {"theme": "system"}
    }


@pytest.mark.parametrize("encrypted", [False, True])
def test_load_private_list(tmp_path, encrypted):
    recipe = recipe_from({**VALID, "private": "private.json"})
    body = json.dumps(["data.token"]).encode()
    directory = tmp_path
    if encrypted:
        directory = tmp_path / "secrets/demo"
        directory.mkdir(parents=True)
        recipe.dir = tmp_path / "apps/demo"
        recipe.vault = Vault(
            directory.parent, identity=lambda: "AGE-SECRET-KEY-1", run=lambda argv, data: body
        )
    recipe.data_dir = directory
    (directory / "private.json").write_bytes(ENVELOPE if encrypted else body)
    loaded = load_private(recipe)
    assert loaded.private == ["data.token"]
    assert loaded.private_file == "private.json"


@pytest.mark.parametrize(
    "content, redact, message",
    [
        (None, [], "reading"),
        ("[]", [], "no selectors"),
        ('{"a": 1}', [], "a list of selectors"),
        ('["apps[id]"]', [], "identity selector"),
        ('["data.token"]', ["data.token"], "both redacted and private"),
    ],
)
def test_broken_private_file_is_fatal(tmp_path, content, redact, message):
    recipe = recipe_from({**VALID, "private": "private.json", "redact": redact})
    recipe.data_dir = tmp_path
    if content is not None:
        (tmp_path / "private.json").write_text(content)
    with pytest.raises(RecipeError, match=message):
        load_private(recipe)


def test_placeholders_expand_in_every_field():
    typing = {"type": {"selector": {"text": "{{artifact}}"}, "text": "{{package}}"}}
    recipe = recipe_from({**VALID, "backup": [typing, VALID["backup"][1]]})
    expanded = recipe.expand()
    assert expanded.backup[0].text == "com.example.demo"
    assert expanded.backup[0].selector is not None
    assert expanded.backup[0].selector.text == "demo.json"
    assert expanded.backup[1].target == "demo.json"


def test_expansion_does_not_mutate_the_recipe():
    recipe = recipe_from(VALID)
    recipe.expand()
    assert recipe.backup[1].target == "{{artifact}}"


def pull_step(target, source="/sdcard/a", **options):
    return {"pull": {"from": source, "to": target, **options}}


def push_step(source, target="/sdcard/a", **options):
    return {"push": {"from": source, "to": target, **options}}


def test_wait_and_scroll_defaults():
    step = json.loads('{"wait": {"selector": {"desc": "x"}}}')
    assert recipe_from({**VALID, "backup": [step, pull_step("demo.json")]}).backup[0].timeout == 10
    scroll = json.loads('{"scroll": {"direction": "down"}}')
    assert recipe_from({**VALID, "backup": [scroll, *VALID["backup"]]}).backup[0].times == 1


LAUNCH = {"launch": {"component": "a/.b"}}
SELECTOR = {"selector": {"text": "x"}}


@pytest.mark.parametrize(
    "step, message",
    [
        ({"press": {}}, 'unknown key "press"'),
        ({**LAUNCH, "sleep": {"seconds": 1}}, "two actions"),
        ({}, "no action key"),
        ("tap", "not an object"),
        ({"tap": {**SELECTOR, "wait": 1}}, 'unknown key "wait"'),
        ({"tap": {**SELECTOR, "duration": "800"}}, "a whole number"),
        ({"tap": {"selector": None}}, "tap: selector: a selector object"),
        ({"wait": {"timeout": True}}, "wait: timeout: a number"),
        ({"if_absent": {"steps": [{}]}}, "if_absent: steps 1: no action key"),
        ({"if_absent": {"steps": {}}}, "if_absent: steps: a list of steps"),
        ({"tap": {"selector": {"name": "x"}}}, 'unknown selector key "name"'),
        ({"tap": {"selector": {}}}, "selector names no field"),
        ({"tap": {"selector": {"text": "x", "index": -1}}}, "index is negative"),
        ({"tap": {**SELECTOR, "duration": -1}}, "duration is negative"),
        ({"tap": {}}, "tap needs selector"),
        ({"wait": {**SELECTOR, "optional": True}}, "not an argument of wait"),
        ({"wait": {**SELECTOR, "timeout": -1}}, "wait timeout must be positive"),
        ({"launch": {}}, "launch needs component"),
        ({"launch": {"component": "com.example"}}, "not package/activity"),
        ({"type": {}}, "type needs text"),
        ({"assert": SELECTOR}, "assert needs checked"),
        ({"key": {"code": "KEY CODE"}}, "invalid key code"),
        ({"scroll": {"direction": "left"}}, "not up or down"),
        ({"scroll": {"direction": "up", "times": -2}}, "at least 1"),
        ({"sleep": {"seconds": 0}}, "must be positive"),
        ({"pull": {"from": "/sdcard/a"}}, "needs from and to"),
        (pull_step("/tmp/a"), "must be relative"),
        (pull_step("../a"), "leaves the export directory"),
        (pull_step("app.py"), "would overwrite the app file"),
        (pull_step("demo.json", "/data/local/tmp/a-*", newest=True), "under /sdcard"),
        (pull_step("demo.json", "/sdcard/a;rm -rf /*", newest=True), "plain glob"),
        ({"capture": {"name": "a b"}}, "invalid capture name"),
    ],
)
def test_step_rejections(step, message):
    with pytest.raises(RecipeError, match=message):
        recipe_from({**VALID, "backup": [step]})


PUSH_ONLY = {
    "package": "com.example.demo",
    "artifact": "payload.zip",
    "restore": [push_step("{{artifact}}", "/sdcard/Download/payload.zip")],
}


def test_a_recipe_that_only_pushes_a_stored_artifact_is_valid():
    recipe = recipe_from(PUSH_ONLY)
    assert recipe.backup == []
    assert recipe.artifact == "payload.zip"
    assert [step.kind for step in recipe.restore] == ["push"]


NO_RESTORE = {"artifact": "", "restore": []}
EMPTY_ARTIFACT = "restore is set but artifact is empty"
WRONG_ARGUMENT = {"tap": {**SELECTOR, "seconds": 3}}


@pytest.mark.parametrize(
    "change, message",
    [
        ({"backup": [*VALID["backup"], push_step("x", "/sdcard/x")]}, "push belongs in restore"),
        ({"restore": [*VALID["restore"], pull_step("x", "/sdcard/x")]}, "pull belongs in backup"),
        ({"restore": [push_step("{{artifact}}", newest=True)]}, "not an argument of push"),
        ({"restore": [push_step("/tmp/payload.json")]}, "must be relative"),
        ({"restore": [push_step("../payload.json")]}, "leaves the export directory"),
        ({"restore": [push_step("app.py")]}, "would overwrite the app file"),
        ({**NO_RESTORE, "backup": []}, "backup is empty"),
        ({"restore": [], "backup": [{"capture": {"name": "main"}}]}, "no restore flow"),
        ({**NO_RESTORE, "backup": [pull_step("x.json")]}, "restore is empty"),
        ({**NO_RESTORE, "backup": [LAUNCH]}, "neither exports nor captures"),
        ({"artifact": "", "backup": [LAUNCH], "restore": [LAUNCH]}, EMPTY_ARTIFACT),
        ({"backup": [pull_step("other.json")]}, "never pulls the artifact"),
        ({"restore": [push_step("other.json")]}, "never pushes the artifact"),
        ({"artifact": "demo.bin", "private": ["a"]}, "private fields need a JSON artifact"),
        ({"private": ["a"], "redact": ["a"]}, "both redacted and private"),
        ({"private": ["data.token", "data.token"]}, "listed twice"),
        ({"private": "private.txt"}, "a JSON file"),
        ({"private": "sub/private.json"}, "bare name"),
        ({"package": "com.example/app"}, "invalid package"),
        ({"artifact": "a b.json"}, "invalid artifact"),
        ({"volatile": ["a/b"]}, "invalid volatile field"),
        ({"omit": ["a/b"]}, "invalid omit field"),
        ({"sort": [" a"]}, "invalid sort field"),
        ({"private": ["a b"]}, "invalid private field"),
        ({"private": ["apps[id]"]}, "identity selector"),
    ],
)
def test_recipe_rejections(change, message):
    with pytest.raises(RecipeError, match=message):
        recipe_from({**VALID, **change})


@pytest.mark.parametrize(
    "body, message",
    [
        ({**PUSH_ONLY, "restore": [push_step("other.zip")]}, "never pushes the artifact"),
        ({"package": "com.example.demo", "restore": [push_step("other.zip")]}, EMPTY_ARTIFACT),
        ({"backup": [WRONG_ARGUMENT]}, 'key "seconds" is not an argument of tap'),
    ],
)
def test_incomplete_recipes(body, message):
    with pytest.raises(RecipeError, match=message):
        recipe_from(body)


def test_selector_string_matches_probe_syntax():
    selector = Selector(desc="Settings", class_name="android.widget.Button", index=2)
    assert str(selector) == "{desc=Settings, class=android.widget.Button, index=2}"


@pytest.mark.parametrize("field", ["absent", "checked"])
def test_wait_accepts_absent_or_checked(field):
    step = wait(text="Dark theme", **{field: True})
    assert step.kind == "wait"
    assert step.selector is not None
    assert step.selector.text == "Dark theme"
    assert getattr(step, field) is True
    validate_step(step)


def setup_recipe(*steps):
    return recipe_from({"package": "com.example.demo", "setup": list(steps)})


def test_a_wait_reads_absent_and_checked_from_the_file():
    absent, checked = setup_recipe(
        {"wait": {"absent": True, "selector": {"text": "Dialog"}}},
        {"wait": {"checked": True, "selector": {"text": "Dark theme"}}},
    ).setup
    assert absent.absent is True
    assert absent.checked is None
    assert checked.absent is False
    assert checked.checked is True


@pytest.mark.parametrize("source", ["dsl", "file"])
def test_scroll_until_is_a_selector(source):
    if source == "dsl":
        step = scroll(times=3, until={"text": "Target"})
        assert step.times == 3
    else:
        action = {"scroll": {"direction": "down", "selector": {"text": "Target"}}}
        step = setup_recipe(action).setup[0]
    assert step.selector is not None
    assert step.selector.text == "Target"
    validate_step(step)


@pytest.mark.parametrize(
    "until, message",
    [({"name": "Target"}, 'unknown selector key "name"'), ("Target", "an object of selector keys")],
)
def test_scroll_rejections(until, message):
    with pytest.raises(RecipeError, match=message):
        scroll(until=until)


@pytest.mark.parametrize(
    "step, message",
    [
        ({"shell": {"command": ""}}, "shell needs command"),
        ({"shell": {"command": "   "}}, "shell command is empty"),
        (
            {"shell": {"command": "ime set a\ncmd statusbar add-tile b"}},
            "shell command spans lines",
        ),
        ({"ensure": {"checked": True}}, "ensure needs selector"),
        ({"ensure": {"selector": {"text": "Dark theme"}}}, "ensure needs checked"),
    ],
)
def test_setup_rejections(step, message):
    with pytest.raises(RecipeError, match=message):
        setup_recipe(step)


def test_shell_expands_the_package_placeholder():
    recipe = setup_recipe({"shell": {"command": "ime set {{package}}/.Ime"}})
    assert recipe.expand().setup[0].command == "ime set com.example.demo/.Ime"


def test_a_recipe_with_only_setup_steps_is_valid():
    recipe = setup_recipe(
        {"shell": {"command": "cmd statusbar add-tile x"}},
        {"assert": {"selector": {"text": "On"}, "checked": True}},
    )
    assert [step.kind for step in recipe.setup] == ["shell", "assert"]
    assert recipe.artifact == ""
    assert recipe.backup == []


def test_ensure_is_a_valid_step():
    recipe = setup_recipe({"ensure": {"checked": True, "selector": {"text": "Dark theme"}}})
    step = recipe.setup[0]
    assert step.kind == "ensure"
    assert step.checked is True
    assert step.selector is not None
    assert step.selector.text == "Dark theme"


@pytest.mark.parametrize("checked", [None, True, False])
def test_an_if_absent_block_holds_its_children(checked):
    step = if_absent(steps=[tap(text="A"), tap(text="B")], text="Missing", checked=checked)
    validate_step(step)
    assert step.kind == "if_absent"
    assert step.checked is checked
    assert step.selector is not None
    assert step.selector.text == "Missing"
    assert [child.kind for child in step.steps] == ["tap", "tap"]


def test_if_absent_rejects_a_non_boolean_checked_state():
    with pytest.raises(RecipeError, match="if_absent: checked: true or false"):
        if_absent(text="Sync", checked="false", steps=[tap(text="Sync")])


PAYLOAD = push("payload.json", "/sdcard/Download/payload.json")
INNER = if_absent(steps=[tap(text="A")], text="Inner")


@pytest.mark.parametrize(
    "step, message",
    [
        (
            wait(text="Dark theme", absent=True, checked=True),
            "wait is either absent or checked, not both",
        ),
        (wait(checked=True), "wait needs selector"),
        (wait(absent=True), "wait needs selector"),
        (if_absent(steps=[], text="Missing"), "if_absent needs at least one step"),
        (if_absent(steps=[tap(text="A")]), "if_absent needs selector"),
        (if_absent(steps=[PAYLOAD], text="Missing"), "if_absent may not contain push"),
        (if_absent(steps=[INNER], text="Missing"), "if_absent may not contain if_absent"),
        (
            if_absent(steps=[tap(text="A"), tap(text="B"), tap()], text="Missing"),
            "if_absent step 3: tap needs selector",
        ),
    ],
)
def test_invalid_dsl_steps(step, message):
    with pytest.raises(RecipeError, match=message):
        validate_step(step)


def test_placeholders_expand_inside_an_if_absent_block():
    children = [{"tap": {"selector": {"text": "{{package}}/.Settings"}}}]
    block = {"if_absent": {"selector": {"text": "{{package}}"}, "steps": children}}
    step = setup_recipe(block).expand().setup[0]
    assert step.selector is not None
    assert step.selector.text == "com.example.demo"
    assert step.steps[0].selector is not None
    assert step.steps[0].selector.text == "com.example.demo/.Settings"


def test_an_if_absent_block_is_read_from_the_file():
    children = [{"tap": {"selector": {"text": text}}} for text in ("A", "B")]
    block = {"if_absent": {"selector": {"text": "Missing"}, "steps": children}}
    step = setup_recipe(block).setup[0]
    assert step.kind == "if_absent"
    assert [child.kind for child in step.steps] == ["tap", "tap"]
    assert step.steps[1].selector is not None
    assert step.steps[1].selector.text == "B"
