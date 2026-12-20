"""Install specs, release lookup, checksums and downloads against an offline release."""

from __future__ import annotations

import hashlib
import http.client
import json
from dataclasses import replace
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest
from support import REPO, VALID, app_file

from androidctl import apps
from androidctl.apps import (
    AppError,
    AppSpec,
    Asset,
    Release,
    StartSpec,
    asset_for,
    describe,
    download,
    expected_hash,
    latest_release,
    load,
)
from uiu.spec import parse as parse_app

ORIGIN = "https://example.invalid"
APK_NAME = "app-arm64-v8a-release.apk"
APK_URL = f"{ORIGIN}/apk"
SHA_URL = f"{ORIGIN}/sha"
DIGEST = "ab" * 32

SPEC = AppSpec(
    name="demo",
    package="com.example.demo",
    release=f"{ORIGIN}/releases/latest",
    assets={
        "arm64-v8a": APK_NAME,
        "armeabi-v7a": "app-armeabi-v7a-release.apk",
        "x86_64": "app-x86_64-release.apk",
        "universal": "app-release.apk",
    },
    checksum="asset",
)

NO_CHECKSUM = {"release": SPEC.release, "assets": {"universal": "app.apk"}}
GOOD = {**NO_CHECKSUM, "checksum": "asset"}


class FakeResponse(BytesIO):
    def __init__(self, body: bytes = b"", status: int = 200):
        super().__init__(body)
        self.status = status


class BrokenBody(FakeResponse):
    """Drop the connection after delivering the first chunk."""

    def read(self, size: int | None = -1) -> bytes:
        if self.tell():
            raise OSError("connection reset")
        return super().read(size)


class FakeWeb:
    """A stand-in for `open_url` that serves a fixed route table."""

    def __init__(self, routes: dict[str, FakeResponse]):
        self.routes = routes
        self.urls: list[str] = []
        self.timeouts: list[float | None] = []

    def __call__(self, url: str, timeout: float | None = None) -> FakeResponse:
        self.urls.append(url)
        self.timeouts.append(timeout)
        return self.routes.get(url, FakeResponse(status=404))


def release_web(apk: bytes = b"", checksum: bytes = b"") -> FakeWeb:
    """Serve a release, an APK, and its checksum."""
    release = {
        "tag_name": "v9.9.9",
        "assets": [
            {
                "name": APK_NAME,
                "browser_download_url": APK_URL,
                "size": len(apk),
                "digest": "sha256:" + DIGEST,
            },
            {"name": APK_NAME + ".sha256", "browser_download_url": SHA_URL, "size": len(checksum)},
        ],
    }
    return FakeWeb(
        {
            SPEC.release: FakeResponse(json.dumps(release).encode()),
            APK_URL: FakeResponse(apk),
            SHA_URL: FakeResponse(checksum),
        }
    )


def resolve(web: FakeWeb) -> tuple[Release, Asset]:
    release = latest_release(SPEC, open_url=web)
    return release, release.find(APK_NAME)


def published_hash(body: bytes) -> str:
    web = release_web(checksum=body)
    release, apk = resolve(web)
    return expected_hash(SPEC, release, apk, open_url=web)


def make_app(
    root: Path,
    name: str = "demo",
    *,
    package: str = SPEC.package,
    install: object = GOOD,
    steps: bool = True,
) -> Path:
    """One app directory: `app.py` carrying the install facts and the walk."""
    body = dict(VALID) if steps else {}
    body.update(package=package, install=install)
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "app.py").write_text(app_file(body))
    return directory


@pytest.mark.parametrize("package", ["dev.imranr.obtainium", "moe.shizuku.privileged.api"])
def test_the_committed_specs_track_the_latest_release(package):
    assert load(package).release.endswith("/releases/latest")


def test_the_committed_obtainium_install_spec_loads() -> None:
    spec = load("dev.imranr.obtainium")
    assert spec.name == "obtainium"
    assert spec.package == "dev.imranr.obtainium"
    assert "ImranR98/Obtainium" in spec.release
    assert spec.checksum == "asset"
    assert spec.assets["universal"] == "app-release.apk"


def test_the_committed_shizuku_install_spec_loads() -> None:
    spec = load("moe.shizuku.privileged.api")
    assert spec.name == "shizuku"
    assert spec.package == "moe.shizuku.privileged.api"
    assert spec.checksum == "digest"
    assert spec.assets["universal"] == "shizuku-next.apk"
    assert spec.start == StartSpec("libshizuku.so", "shizuku_server")
    recipe = parse_app(REPO / "policy/data/shizuku/app.py").recipe
    assert recipe is not None and recipe.setup and not recipe.artifact


def test_a_second_app_is_added_without_touching_shared_code(tmp_path: Path) -> None:
    for name in ("alpha", "beta"):
        assets = {"arm64-v8a": f"{name}-arm64.apk", "universal": f"{name}.apk"}
        install = dict(GOOD, assets=assets, hint=f"open {name}")
        make_app(tmp_path, name, package=f"com.example.{name}", install=install)

    for name in ("alpha", "beta"):
        spec = load(f"com.example.{name}", tmp_path)
        assert spec.name == name
        assert spec.package == f"com.example.{name}"
        assert spec.release == "https://example.invalid/releases/latest"
        assert asset_for(spec, ["arm64-v8a"]) == f"{name}-arm64.apk"
        assert spec.hint == f"open {name}"


def test_bootstrap_scans_once_in_requested_order_and_detects_duplicates(tmp_path, monkeypatch):
    seen = []

    def counted(path):
        seen.append(path.parent.name)
        return parse_app(path)

    monkeypatch.setattr(apps, "parse", counted)
    packages = ["com.example.beta", "com.example.alpha"]
    for package in packages:
        make_app(tmp_path, package.split(".")[-1], package=package)
    assert [app.package for app in apps.load_many(packages, tmp_path)] == packages
    assert seen == ["alpha", "beta"]
    make_app(tmp_path, "copy", package=packages[1])
    with pytest.raises(AppError, match="more than one app file"):
        apps.load_many(packages, tmp_path)


def test_an_install_only_app_needs_no_recipe(tmp_path: Path) -> None:
    make_app(tmp_path, steps=False)
    spec = load("com.example.demo", tmp_path)
    assert spec.name == "demo"
    assert spec.package == "com.example.demo"


def test_an_app_file_in_the_private_tree_is_found(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets"
    make_app(secrets, "hidden", package="com.example.hidden", steps=False)

    spec = load("com.example.hidden", tmp_path / "apps", secrets)

    assert spec.name == "hidden"
    assert spec.package == "com.example.hidden"


@pytest.mark.parametrize("package", ["nope", "com.example/app", "com.example."])
def test_load_refuses_an_app_file_with_a_bad_package(tmp_path: Path, package: str) -> None:
    make_app(tmp_path, package=package)
    with pytest.raises(AppError, match="Android package id"):
        load("com.example.demo", tmp_path)


@pytest.mark.parametrize("package", ["../x", "nope"])
def test_load_rejects_a_bad_package(tmp_path: Path, package: str) -> None:
    make_app(tmp_path)
    with pytest.raises(AppError, match="not a package name"):
        load(package, tmp_path)


def test_load_rejects_a_folder_that_is_not_an_app_name(tmp_path: Path) -> None:
    make_app(tmp_path, name="Bad Name")
    with pytest.raises(AppError, match="not a normalized app name"):
        load("com.example.demo", tmp_path)


@pytest.mark.parametrize(
    ("install", "match"),
    [
        (None, "no app file declares an install"),
        ({}, '"release" is an https URL'),
        (NO_CHECKSUM, '"checksum" is'),
        (dict(GOOD, checksum="sha1"), '"checksum" is'),
        (dict(GOOD, start="x"), '"start" is an object'),
        (dict(GOOD, start={"library": "libx.so", "process": "x", "extra": "y"}), "unknown start"),
        (dict(GOOD, start={"library": "../libx.so", "process": "x"}), '"library"'),
        (dict(GOOD, start={"library": "libx.so", "process": "x y"}), '"process"'),
        ([], "install is an object"),
        (dict(GOOD, nope=1), 'unknown field "nope"'),
        (dict(GOOD, release="http://x/releases/latest"), "https URL"),
        (dict(GOOD, release="https://x/releases/tag/v1.2.3"), "must end in /releases/latest"),
        (dict(GOOD, assets={}), "maps an ABI"),
        (dict(GOOD, assets={"arm64-v8a": "app.apk"}), "universal"),
        (dict(GOOD, assets={"universal": 1}), "maps an ABI"),
        (dict(GOOD, hint=1), '"hint"'),
    ],
)
def test_load_rejects_an_invalid_install_spec(tmp_path: Path, install: object, match: str) -> None:
    make_app(tmp_path, install=install)
    with pytest.raises(AppError, match=match):
        load("com.example.demo", tmp_path)


@pytest.mark.parametrize(
    ("abilist", "want"),
    [
        (["arm64-v8a"], "app-arm64-v8a-release.apk"),
        (["arm64-v8a", "armeabi-v7a"], "app-arm64-v8a-release.apk"),
        (["armeabi-v7a"], "app-armeabi-v7a-release.apk"),
        (["x86_64"], "app-x86_64-release.apk"),
        (["mips"], "app-release.apk"),
        ([], "app-release.apk"),
    ],
)
def test_asset_for_picks_the_device_abi(abilist: list[str], want: str) -> None:
    assert asset_for(SPEC, abilist) == want


def test_latest_release_and_find() -> None:
    web = release_web()
    release, apk = resolve(web)
    assert release.tag == "v9.9.9"
    assert apk == Asset(APK_NAME, APK_URL, size=0, digest="sha256:" + DIGEST)
    assert release.find_checksum(apk).name == APK_NAME + ".sha256"
    assert web.timeouts == [120]

    with pytest.raises(AppError) as caught:
        release.find("nope.apk")
    assert str(caught.value) == 'release v9.9.9 has no asset "nope.apk"'


def test_find_checksum_refuses_a_release_without_one() -> None:
    release = Release("v1", (Asset("app.apk", f"{ORIGIN}/app.apk"),))
    with pytest.raises(AppError) as caught:
        release.find_checksum(release.find("app.apk"))
    assert str(caught.value) == 'release v1 has no asset "app.apk.sha256"'


def test_latest_release_rejects_a_non_200() -> None:
    web = FakeWeb({SPEC.release: FakeResponse(status=404)})
    with pytest.raises(AppError) as caught:
        latest_release(SPEC, open_url=web)
    assert str(caught.value) == "demo release: 404 Not Found"


@pytest.mark.parametrize(
    "body", [f"{DIGEST}\n", f"{DIGEST}  {APK_NAME}\n", f"{DIGEST.upper()}  {APK_NAME}\n"]
)
def test_expected_hash_parses_the_digest(body: str) -> None:
    assert published_hash(body.encode()) == DIGEST


@pytest.mark.parametrize("body", [b"\n", b"not-a-digest\n", b"ab" * 31 + b"\n", b"zz" * 32 + b"\n"])
def test_expected_hash_rejects_non_digest(body: bytes) -> None:
    with pytest.raises(AppError):
        published_hash(body)


def test_expected_hash_rejects_an_empty_body() -> None:
    with pytest.raises(AppError) as caught:
        published_hash(b"")
    assert str(caught.value) == f"{APK_NAME}.sha256 is empty"


def release_hash(digest: str) -> str:
    apk = Asset(APK_NAME, APK_URL, digest=digest)
    return expected_hash(replace(SPEC, checksum="digest"), Release("v1"), apk)


@pytest.mark.parametrize("digest", ["sha256:" + DIGEST, "SHA256:" + DIGEST.upper()])
def test_expected_hash_uses_the_release_digest(digest: str) -> None:
    assert release_hash(digest) == DIGEST


@pytest.mark.parametrize(
    "digest", ["", "sha256:", "md5:" + DIGEST, "sha256:" + "ab" * 31, "sha256:" + "zz" * 32]
)
def test_expected_hash_refuses_a_bad_release_digest(digest: str) -> None:
    with pytest.raises(AppError, match="has no sha256 digest"):
        release_hash(digest)


def test_download_verifies_the_checksum(tmp_path: Path) -> None:
    body = b"an apk, honestly"
    web = release_web(body, (hashlib.sha256(body).hexdigest() + "\n").encode())
    release, apk = resolve(web)
    want = expected_hash(SPEC, release, apk, open_url=web)

    directory = tmp_path / "demo"
    path = download(apk, want, directory, open_url=web)
    assert path == directory / APK_NAME
    assert path.read_bytes() == body


def test_download_rejects_a_mismatch_and_removes_the_file(tmp_path: Path) -> None:
    # Installing whatever a release served is an unsigned remote code execution
    # path on the user's phone, so a mismatch must leave nothing behind.
    body = b"the real apk"
    web = release_web(body, ("0" * 64 + "\n").encode())
    release, apk = resolve(web)
    want = expected_hash(SPEC, release, apk, open_url=web)

    directory = tmp_path / "demo"
    with pytest.raises(AppError) as caught:
        download(apk, want, directory, open_url=web)

    message = str(caught.value)
    assert "checksum mismatch" in message
    assert f"publisher says {want}" in message
    assert f"downloaded     {hashlib.sha256(body).hexdigest()}" in message
    assert "refusing to install" in message
    assert not (directory / APK_NAME).exists()


@pytest.mark.parametrize("previous", [None, b"previous"])
def test_http_error_leaves_download_target_unchanged(tmp_path, previous):
    missing = Asset("x.apk", f"{ORIGIN}/missing")
    directory = tmp_path / "demo"
    target = directory / "x.apk"
    if previous:
        directory.mkdir()
        target.write_bytes(previous)

    with pytest.raises(AppError) as caught:
        download(missing, "0" * 64, directory, open_url=release_web())
    assert str(caught.value) == "x.apk: 404 Not Found"
    if previous:
        assert target.read_bytes() == previous
    else:
        assert not target.exists()


def test_download_removes_a_file_when_the_body_fails(tmp_path: Path) -> None:
    web = release_web()
    web.routes[APK_URL] = BrokenBody(b"partial")
    _, apk = resolve(web)

    directory = tmp_path / "demo"
    with pytest.raises(AppError, match="connection reset"):
        download(apk, "0" * 64, directory, open_url=web)
    assert not (directory / APK_NAME).exists()


def test_describe_shows_the_checksum_before_installing() -> None:
    text = describe(Release("v1.2.3"), Asset("app.apk", f"{ORIGIN}/app.apk"), "a" * 64)

    for want in ("v1.2.3", "app.apk", "example.invalid", "sha256", "a" * 64):
        assert want in text
    assert text == ("v1.2.3 app.apk\n  https://example.invalid/app.apk\n  sha256 " + "a" * 64)


@pytest.mark.parametrize("response", [BrokenBody(b"incomplete"), FakeResponse(b"mismatch")])
def test_bad_replacement_preserves_verified_apk_and_cleans_staging(tmp_path, response):
    previous = tmp_path / APK_NAME
    previous.write_bytes(b"verified")
    apk = Asset(APK_NAME, APK_URL)
    with pytest.raises(AppError):
        download(apk, DIGEST, tmp_path, open_url=FakeWeb({apk.url: response}))
    assert list(tmp_path.iterdir()) == [previous]
    assert previous.read_bytes() == b"verified"


def test_interrupted_download_never_exposes_unverified_bytes(tmp_path):
    class Interrupted(FakeResponse):
        def read(self, size=-1):
            if self.tell():
                assert not (tmp_path / APK_NAME).exists()
                raise KeyboardInterrupt
            return super().read(size)

    web = FakeWeb({ORIGIN: Interrupted(b"partial bytes")})
    with pytest.raises(KeyboardInterrupt):
        download(Asset(APK_NAME, ORIGIN), DIGEST, tmp_path, open_url=web)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["", "..", "subfolder/app.apk", "../app.apk"])
def test_download_requires_a_single_filename(tmp_path, name):
    web = FakeWeb({})
    with pytest.raises(AppError, match="single filename"):
        download(Asset(name, ORIGIN), DIGEST, tmp_path, open_url=web)
    assert not web.urls


class TruncatedResponse(FakeResponse):
    def read(self, size: int | None = -1) -> bytes:
        raise http.client.IncompleteRead(b"x", 999)


def truncated(url, *, timeout=None):
    return TruncatedResponse()


def refused(url, *, timeout=None):
    status = 403 if url == SPEC.release else 404
    raise HTTPError(url, status, http.client.responses[status], Message(), None)


@pytest.mark.parametrize(
    "open_url, reason",
    [(refused, "demo release: 403 Forbidden"), (truncated, "fetching demo release")],
)
def test_release_fetch_error_names_the_app(open_url, reason):
    with pytest.raises(AppError, match=reason):
        latest_release(SPEC, open_url=open_url)


@pytest.mark.parametrize(
    "open_url, reason",
    [(refused, "app.apk.sha256: 404 Not Found"), (truncated, "fetching app.apk.sha256")],
)
def test_checksum_fetch_error_names_the_asset(open_url, reason):
    apk = Asset("app.apk", "https://x/app.apk")
    checksum = Asset("app.apk.sha256", "https://x/app.apk.sha256")
    with pytest.raises(AppError, match=reason):
        expected_hash(SPEC, Release("v1", (checksum,)), apk, open_url=open_url)
