"""Install the latest release declared in a public or private app.py.

Android checks that an APK is signed, not who signed it. Verify the publisher's
.sha256 or GitHub's asset digest before returning any file.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import urlopen

from uiu import DEFAULT_APPS
from uiu.recipe import RecipeError, valid_package
from uiu.spec import App, parse
from uiu.store import StoreError, app_files

UNIVERSAL = "universal"

# A stalled connection must fail instead of hanging a bootstrap.
TIMEOUT = 120

# Read and hash in chunks so an APK never has to fit in memory.
CHUNK = 64 * 1024

_START_KEYS = ("library", "process")
_BARE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA256 = re.compile(r"[a-f0-9]{64}")


class AppError(RuntimeError):
    """A release, checksum, or download that cannot be trusted."""


@dataclass(frozen=True)
class StartSpec:
    """The native starter a release ships, and the process it spawns."""

    library: str
    process: str


@dataclass(frozen=True)
class AppSpec:
    """One app's install facts, keyed by the package it provides."""

    name: str
    package: str
    release: str
    assets: dict[str, str]
    checksum: str
    hint: str = ""
    start: StartSpec | None = None


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int = 0
    digest: str = ""


@dataclass(frozen=True)
class Release:
    tag: str
    assets: tuple[Asset, ...] = ()

    def find(self, name: str) -> Asset:
        for asset in self.assets:
            if asset.name == name:
                return asset
        raise AppError(f'release {self.tag} has no asset "{name}"')

    def find_checksum(self, apk: Asset) -> Asset:
        """A missing checksum must fail, never skip verification."""
        return self.find(apk.name + ".sha256")


def load(
    package: str, apps: Path | str = DEFAULT_APPS, secrets: Path | str | None = None
) -> AppSpec:
    return load_many([package], apps, secrets)[0]


def load_many(
    packages: Sequence[str], apps: Path | str = DEFAULT_APPS, secrets: Path | str | None = None
) -> list[AppSpec]:
    """Validate all install declarations once and resolve the bootstrap list in order."""
    if not packages:
        return []
    for package in packages:
        if not valid_package(package):
            raise AppError(f'not a package name: "{package}"')

    specs: dict[str, list[AppSpec]] = {}
    try:
        for path in app_files(apps, secrets):
            app = parse(path)
            if app.install is not None:
                specs.setdefault(app.package, []).append(_spec(path, app))
    except (StoreError, RecipeError) as error:
        raise AppError(str(error)) from error

    result = []
    for package in packages:
        matching = specs.get(package)
        if not matching:
            raise AppError(
                f'no app file declares an install for "{package}" in the policy or private tree'
            )
        if len(matching) > 1:
            names = ", ".join(spec.name for spec in matching)
            raise AppError(f'package "{package}" is declared by more than one app file: {names}')
        result.append(matching[0])
    return result


def _spec(path: Path, app: App) -> AppSpec:
    # spec.parse already validated the folder and install field names.
    payload: dict[str, Any] = app.install or {}

    release = payload.get("release")
    if not isinstance(release, str) or not release.startswith("https://"):
        raise AppError(f'{path}: "release" is an https URL')
    if not urlparse(release).path.rstrip("/").endswith("/releases/latest"):
        raise AppError(
            f'{path}: "release" must end in /releases/latest, so an install cannot go stale'
        )

    checksum = payload.get("checksum")
    if checksum not in ("asset", "digest"):
        raise AppError(f'{path}: "checksum" is "asset" or "digest"')

    raw_assets = payload.get("assets")
    if (
        not isinstance(raw_assets, dict)
        or not raw_assets
        or not all(isinstance(name, str) and name for name in raw_assets.values())
    ):
        raise AppError(f'{path}: "assets" maps an ABI to a release asset name')
    assets = {str(abi): name for abi, name in raw_assets.items()}
    if UNIVERSAL not in assets:
        raise AppError(f'{path}: "assets" needs a "{UNIVERSAL}" fallback')

    hint = payload.get("hint", "")
    if not isinstance(hint, str):
        raise AppError(f'{path}: "hint" is a string')

    start = _start(path, payload.get("start"))
    return AppSpec(app.name, app.package, release, assets, checksum, hint, start)


def _start(path: Path, raw: Any) -> StartSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise AppError(f'{path}: "start" is an object')
    for key in raw:
        if key not in _START_KEYS:
            raise AppError(f'{path}: unknown start field "{key}"')
    library = raw.get("library")
    process = raw.get("process")
    if not isinstance(library, str) or not _BARE_RE.match(library):
        raise AppError(f'{path}: "library" is a native library file name')
    if not isinstance(process, str) or not _BARE_RE.match(process):
        raise AppError(f'{path}: "process" is a process name')
    return StartSpec(library, process)


def asset_for(spec: AppSpec, abilist: Sequence[str]) -> str:
    """Device ABIs are best first. Fall back to the universal build."""
    for abi in abilist:
        if abi in spec.assets:
            return spec.assets[abi]
    return spec.assets[UNIVERSAL]


@contextmanager
def _fetch(url: str, label: str, open_url: Callable[..., Any]) -> Iterator[Any]:
    """Keep HTTP failures and interrupted reads consistent for every release asset."""
    try:
        with open_url(url, timeout=TIMEOUT) as response:
            if response.status != 200:
                raise AppError(f"{label}: {_status(response.status)}")
            yield response
    except HTTPError as error:
        raise AppError(f"{label}: {_status(error.code)}") from error
    except (http.client.HTTPException, OSError) as error:
        raise AppError(f"fetching {label}: {error}") from error


def latest_release(spec: AppSpec, *, open_url: Callable[..., Any] = urlopen) -> Release:
    with _fetch(spec.release, f"{spec.name} release", open_url) as response:
        body = response.read()
    try:
        payload: Any = json.loads(body)
        tag = str(payload["tag_name"])
        assets = tuple(
            Asset(
                name=str(item["name"]),
                url=str(item["browser_download_url"]),
                size=int(item.get("size", 0)),
                digest=str(item.get("digest") or ""),
            )
            for item in payload["assets"]
        )
    except (KeyError, TypeError, ValueError) as error:
        raise AppError(f"parsing release metadata: {error}") from error
    return Release(tag, assets)


def expected_hash(
    spec: AppSpec, release: Release, apk: Asset, *, open_url: Callable[..., Any] = urlopen
) -> str:
    """Use only the checksum source declared by the app."""
    if spec.checksum == "digest":
        return _digest(apk)
    return _published_hash(release.find_checksum(apk), open_url=open_url)


def _digest(apk: Asset) -> str:
    prefix, _, value = apk.digest.partition(":")
    digest = value.lower()
    if prefix.lower() != "sha256" or not _SHA256.fullmatch(digest):
        raise AppError(f"{apk.name} has no sha256 digest in the release metadata")
    return digest


def _published_hash(asset: Asset, *, open_url: Callable[..., Any] = urlopen) -> str:
    """The publisher may include a filename after the digest."""
    with _fetch(asset.url, asset.name, open_url) as response:
        fields = response.read().split()
    if not fields:
        raise AppError(f"{asset.name} is empty")
    digest = fields[0].decode("ascii", "replace").lower()
    if not _SHA256.fullmatch(digest):
        raise AppError(f"{asset.name} does not hold a sha256 digest: {digest!r}")
    return digest


def download(
    asset: Asset, want: str, directory: Path | str, *, open_url: Callable[..., Any] = urlopen
) -> Path:
    """Stage on the destination filesystem so a failure leaves the last verified APK intact."""
    if asset.name in ("", ".", "..") or Path(asset.name).name != asset.name:
        raise AppError("a release asset must have a single filename")
    target = Path(directory)
    path = target / asset.name
    try:
        target.mkdir(parents=True, exist_ok=True, mode=0o755)
        with tempfile.TemporaryDirectory(dir=target) as staging:
            staged = Path(staging) / "download"
            with _fetch(asset.url, asset.name, open_url) as response:
                got = _copy_verified(response, staged, asset.name)
            if got != want:
                raise AppError(
                    f"{asset.name} checksum mismatch\n"
                    f"  publisher says {want}\n"
                    f"  downloaded     {got}\n"
                    "refusing to install; retry, and if it persists, investigate the release"
                )
            staged.replace(path)
    except OSError as error:
        raise AppError(f"saving {asset.name}: {error}") from error
    return path


def _copy_verified(response: Any, path: Path, name: str) -> str:
    """Stream a response to `path`, returning the SHA-256 of what was written."""
    digest = hashlib.sha256()
    try:
        with path.open("wb") as file:
            while chunk := response.read(CHUNK):
                digest.update(chunk)
                if file.write(chunk) != len(chunk):
                    raise AppError(f"downloading {name}: short write to {path}")
    except (OSError, http.client.HTTPException) as error:
        raise AppError(f"downloading {name}: {error}") from error
    return digest.hexdigest()


def _status(code: int) -> str:
    reason = http.client.responses.get(code, "")
    return f"{code} {reason}".strip()


def describe(release: Release, asset: Asset, digest: str) -> str:
    return f"{release.tag} {asset.name}\n  {asset.url}\n  sha256 {digest}"
