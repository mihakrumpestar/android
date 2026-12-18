"""App declarations, profile rows and file validation."""

import pytest
from support import VALID, app_file

from uiu import spec
from uiu.dsl import ensure, pull, push, shell, tap
from uiu.recipe import RecipeError

PACKAGE = "com.example.demo"
CAMERA = "android.permission.CAMERA"
POLICY = {
    "permissions": {CAMERA: ("granted", "scan codes")},
    "appops": {"REQUEST_INSTALL_PACKAGES": ("allow", "self update")},
    "roles": {"android.app.role.HOME": "the launcher"},
    "doze": ("allow", "stay awake for alarms"),
}
INSTALL = {
    "release": "https://example.invalid/releases/latest",
    "checksum": "asset",
    "assets": {"universal": "demo.apk"},
}
MINIMAL_APP = "from uiu.spec import build\nAPP = build(package='com.example.demo')\n"
EMPTY_SHELL = (
    "from uiu.dsl import app, shell\nAPP = app(package='com.example.demo', setup=[shell('')])"
)
SHELL = "APP = app(package='com.example.demo', setup=[shell('cmd statusbar add-tile x')])"
ENSURE = "APP = app(package='com.example.demo', setup=[ensure(True, text='X')])"
BLOCK = "APP = app(package='com.example.demo', setup=[if_absent(steps=[tap(text='A')], text='Missing')])"


@pytest.mark.parametrize("source", ["build", "json"])
def test_documented_facts_round_trip(tmp_path, source):
    if source == "build":
        app = spec.build(
            package=PACKAGE,
            install=INSTALL,
            **POLICY,
            artifact="demo.json",
            backup=[tap(desc="Settings"), pull("/sdcard/Download/a.json", "{{artifact}}")],
            restore=[push("{{artifact}}", "/sdcard/Download/{{artifact}}")],
        )
    else:
        app = write_app(tmp_path, app_file({**VALID, **POLICY, "install": INSTALL}))
    assert app.package == PACKAGE
    assert app.install is not None
    assert app.permissions == {"android.permission.CAMERA": ("granted", "scan codes")}
    assert app.appops == {"REQUEST_INSTALL_PACKAGES": ("allow", "self update")}
    assert app.roles == {"android.app.role.HOME": "the launcher"}
    assert app.doze == ("allow", "stay awake for alarms")
    assert app.recipe is not None
    assert app.recipe.artifact == "demo.json"


def test_rows_names_every_namespace():
    assert spec.build(package=PACKAGE, **POLICY).rows() == [
        ("permissions", "com.example.demo:android.permission.CAMERA", "granted", "scan codes"),
        ("appops", "com.example.demo:REQUEST_INSTALL_PACKAGES", "allow", "self update"),
        ("role", "android.app.role.HOME", "com.example.demo", "the launcher"),
        ("deviceidle", "com.example.demo", "allow", "stay awake for alarms"),
    ]


def test_a_policy_only_app_has_no_recipe_and_no_rows():
    app = spec.build(package=PACKAGE)
    assert app.recipe is None
    assert app.rows() == []


@pytest.mark.parametrize("package", ["", "demo", "com.example/app", 1])
def test_invalid_package(package):
    with pytest.raises(RecipeError, match="not an Android package id"):
        spec.build(package=package)


@pytest.mark.parametrize(
    "field, value, message",
    [
        ("permissions", {CAMERA: ("granted", " ")}, "needs a reason"),
        ("permissions", {CAMERA: ("allow", "x")}, "is one of granted, revoked"),
        ("permissions", {"a b": ("granted", "x")}, "letters, digits, dot, asterisk"),
        ("permissions", {CAMERA: ("grantedX", "x")}, "has invalid value"),
        ("roles", {"android.app.role.HOME.extra": "the launcher"}, "android.app.role name"),
        ("roles", {"HOME": "the launcher"}, "android.app.role name"),
        ("roles", {"android.app.role.HOME": ""}, "needs a reason"),
        ("install", {"nope": 1}, 'install: unknown field "nope"'),
        ("doze", ("yes", "why"), "allow, ignore"),
    ],
)
def test_invalid_policy(field, value, message):
    with pytest.raises(RecipeError, match=message):
        spec.build(package=PACKAGE, **{field: value})


def write_app(tmp_path, body: str):
    path = tmp_path / "demo/app.py"
    path.parent.mkdir()
    path.write_text(body)
    return spec.parse(path)


@pytest.mark.parametrize(
    "filename, body, message",
    [
        ("app.py", b"PACKAGE = 'com.example.demo'\n", "set APP = app"),
        ("app.py", b"raise ValueError('boom')\n", "ValueError: boom"),
        ("app.py", b'APP = "\xff"\n', "not UTF-8"),
        ("recipe.py", app_file().encode(), "must be named app.py"),
        ("Not Normalized/app.py", app_file().encode(), "normalized app name"),
        ("policy.py", MINIMAL_APP.encode(), "must be named app.py"),
        ("demo/app.py", b"PACKAGE = 'com.example.demo'\n", "set APP = app"),
        ("demo/app.py", b"APP = {'package': 'com.example.demo'}\n", "set APP = app"),
        ("demo/app.py", EMPTY_SHELL.encode(), "shell needs command"),
        *[
            (f"{name}/app.py", MINIMAL_APP.encode(), "not a normalized app name")
            for name in ("Not Normalized", "Under_score", ".hidden", "a b")
        ],
    ],
)
def test_app_file_rejections(tmp_path, filename, body, message):
    path = tmp_path / filename
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(body)
    with pytest.raises(RecipeError, match=message) as caught:
        spec.parse(path)
    assert str(path) in str(caught.value)
    assert message in str(caught.value)


def test_parse_sets_the_name_and_directory(tmp_path):
    app = write_app(tmp_path, MINIMAL_APP)
    assert app.name == "demo"
    assert app.dir == tmp_path / "demo"
    assert app.path == tmp_path / "demo/app.py"


def test_build_accepts_a_setup_walk():
    setup = [ensure(True, text="X"), shell("cmd statusbar add-tile x")]
    app = spec.build(package=PACKAGE, setup=setup)
    assert app.recipe is not None
    assert [step.kind for step in app.recipe.setup] == ["ensure", "shell"]


@pytest.mark.parametrize(
    "declaration, kind, command",
    [
        (SHELL, "shell", "cmd statusbar add-tile x"),
        (ENSURE, "ensure", ""),
        (BLOCK, "if_absent", ""),
    ],
)
def test_setup_only_file(tmp_path, declaration, kind, command):
    imports = "from uiu.dsl import app, ensure, if_absent, shell, tap\n"
    app = write_app(tmp_path, imports + declaration)
    assert app.recipe is not None
    assert app.recipe.artifact == ""
    assert app.recipe.backup == []
    assert app.recipe.restore == []
    assert len(app.recipe.setup) == 1
    step = app.recipe.setup[0]
    assert step.kind == kind
    assert step.command == command
    if kind == "if_absent":
        assert len(step.steps) == 1
        assert step.steps[0].kind == "tap"
