"""Device command entry points, policy loading and app bootstrap."""

from __future__ import annotations

import re
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import TextIO

from uiu import DEFAULT_APPS
from uiu import spec as app_module
from uiu.store import StoreError, app_files

from . import apps, debloat, profile, profile_commands
from .adb import Device
from .command_support import CommandError, quote
from .package_commands import disable, health, report, restore_packages
from .profile_commands import revert

__all__ = [
    "INIT_FILE",
    "POLL",
    "START_TIMEOUT",
    "CommandError",
    "app_rows",
    "apply",
    "disable",
    "health",
    "init_device",
    "install_app",
    "load_policy",
    "load_profiles",
    "merge_entries",
    "report",
    "restore_packages",
    "revert",
    "start_app",
    "verify",
]

INIT_FILE = "policy/init.txt"
START_TIMEOUT = 30.0
POLL = 0.5
_ABI_QUERY = "getprop ro.product.cpu.abilist"


def apply(
    device: Device,
    files: list[str] | None = None,
    state: Path | str = ".state",
    *,
    yes: bool = False,
    entries: profile.Profile | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Report every profile entry, and write the ones that differ with --yes."""
    selected = load_policy(files) if entries is None else entries
    return profile_commands.apply(device, selected, state, yes=yes, out=out, err=err)


def verify(
    device: Device,
    files: list[str] | None = None,
    *,
    entries: profile.Profile | None = None,
    out: TextIO | None = None,
) -> int:
    """Report where the device differs from the profiles. Writes nothing."""
    selected = load_policy(files) if entries is None else entries
    return profile_commands.verify(device, selected, out=out)


def install_app(
    device: Device,
    spec: apps.AppSpec,
    state: Path | str = ".state",
    *,
    asset: str = "",
    dry_run: bool = False,
    out: TextIO | None = None,
) -> int:
    """Resolve, verify and install an app from its release."""
    stream = out or sys.stdout
    release = apps.latest_release(spec)
    name = asset
    if not name:
        result = device.shell(_ABI_QUERY)
        if not result.ok or not result.out.strip():
            raise CommandError("could not read ro.product.cpu.abilist from the device")
        name = apps.asset_for(spec, result.out.strip().split(","))
    apk = release.find(name)
    want = apps.expected_hash(spec, release, apk)

    print(apps.describe(release, apk, want), file=stream)
    if dry_run:
        print("\ndry run: nothing downloaded, nothing installed", file=stream)
        return 0

    path = apps.download(apk, want, Path(state) / spec.name)
    print(f"verified  {path}", file=stream)
    device.run("install", "-r", str(path))

    if debloat.state_of(debloat.states(device), spec.package) != debloat.ENABLED:
        raise CommandError(f"install reported success but {spec.package} is not enabled")
    print(f"installed {spec.package}", file=stream)
    if spec.hint:
        print(f"\nNext: {spec.hint}", file=stream)
    return 0


# Android ABI to the directory name a native library lives under on the device.
_LIB_DIR = {
    "arm64-v8a": "arm64",
    "armeabi-v7a": "arm",
    "armeabi": "armeabi",
    "x86": "x86",
    "x86_64": "x86_64",
    "mips": "mips",
    "mips64": "mips64",
    "riscv64": "riscv64",
}

# An app directory carries a base64 hash, so "=" is part of a real path.
_STARTER_RE = re.compile(r"^/[A-Za-z0-9._~+/=-]+$")


def start_app(
    device: Device,
    spec: apps.AppSpec,
    *,
    out: TextIO | None = None,
    timeout: float = START_TIMEOUT,
) -> None:
    """Always run the starter: it replaces the previous server after an update."""
    stream = out or sys.stdout
    start = spec.start
    if start is None:
        return

    libdir = _apk_path(device, spec).parent / "lib"
    abis = [abi for abi in device.shell(_ABI_QUERY).out.strip().split(",") if abi]

    for abi in abis:
        libabi = _LIB_DIR.get(abi)
        if libabi is None:
            continue
        candidate = _first_line(device.shell(f"ls {libdir / libabi / start.library}").out)
        if candidate:
            break
    else:
        raise CommandError(f"could not find {start.library} under {libdir} for {', '.join(abis)}")
    if not _starter_path(candidate, start.library):
        raise CommandError(f"unexpected starter path {quote(candidate)}")

    result = device.shell(candidate)
    if not result.ok:
        message = result.err.strip() or result.out.strip()
        raise CommandError(f"{spec.name} starter failed: {message}")

    deadline = time.monotonic() + timeout
    while True:
        if _pid(device, start.process):
            print(f"started   {spec.name} ({start.process})", file=stream)
            return
        # The deadline is checked before sleeping, so timeout=0 fails at once.
        if time.monotonic() >= deadline:
            raise CommandError(f"{spec.name} started but {start.process} is not running")
        time.sleep(POLL)


def _first_line(output: str) -> str:
    return next((line.strip() for line in output.splitlines() if line.strip()), "")


def _apk_path(device: Device, spec: apps.AppSpec) -> Path:
    line = _first_line(device.shell(f"pm path {spec.package}").out)
    if not line.startswith("package:"):
        raise CommandError(f"could not find the APK path for {spec.package}")
    return Path(line.removeprefix("package:"))


def _pid(device: Device, process: str) -> bool:
    result = device.shell(f"pidof {process}")
    return result.ok and bool(result.out.strip())


def _starter_path(candidate: str, library: str) -> bool:
    return bool(
        _STARTER_RE.match(candidate) and ".." not in candidate and candidate.endswith("/" + library)
    )


def init_device(
    device: Device,
    specs: list[apps.AppSpec],
    state: Path | str = ".state",
    *,
    dry_run: bool = False,
    out: TextIO | None = None,
) -> int:
    """Install each bootstrap app in order, then start its service."""
    for spec in specs:
        install_app(device, spec, state, dry_run=dry_run, out=out)
        if not dry_run:
            start_app(device, spec, out=out)
    return 0


def load_policy(files: list[str] | None = None, apps: Path | str = DEFAULT_APPS) -> profile.Profile:
    """Merge settings with per-app declarations from both trees."""
    paths = files or ["policy/profile.conf"]
    sources = [(path, _read_profile(path)) for path in paths]
    try:
        for path in app_files(apps):
            sources.append((str(path), app_rows(app_module.parse(path))))
    except (StoreError, app_module.RecipeError) as error:
        raise CommandError(str(error)) from error
    return merge_entries(sources)


def merge_entries(sources: Iterable[tuple[str, profile.Profile]]) -> profile.Profile:
    """Keep declaration order and both paths in duplicate-key diagnostics."""
    merged: profile.Profile = []
    seen: dict[str, str] = {}
    for source, entries in sources:
        for entry in entries:
            name = profile.key(entry)
            if name in seen:
                raise CommandError(f"{source}: {name} is also declared in {seen[name]}")
            seen[name] = source
            merged.append(entry)
    return merged


def app_rows(app: app_module.App) -> profile.Profile:
    """Check store names before any device access."""
    rows: profile.Profile = []
    for namespace, entry_key, value, reason in app.rows():
        if profile.section_store(namespace) is None:
            raise CommandError(f"{app.path}: unknown section [{namespace}]")
        rows.append(profile.Entry(namespace, entry_key, value, reason))
    return rows


def load_profiles(paths: list[str]) -> profile.Profile:
    if not paths:
        raise CommandError("no profile paths supplied")
    return merge_entries((path, _read_profile(path)) for path in paths)


def _read_profile(path: str) -> profile.Profile:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise CommandError(f"reading {path}: not UTF-8: {error}") from error
    except OSError as error:
        raise CommandError(f"reading {path}: {error}") from error
    try:
        return profile.parse(text)
    except ValueError as error:
        raise CommandError(f"{path}: {error}") from error
