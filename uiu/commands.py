"""Unlock before device access and show the failing screen on recipe errors."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from . import artifacts, publication, runner, vault
from . import store as stores
from .device import Device, DeviceError, UiDevice
from .recipe import Recipe, RecipeError, Step, parse_selector, parse_step, validate_step
from .spec import App
from .split import SplitError
from .tree import Selector, TreeError, probe_rows, render_probe, unlabelled_clickable


class CommandError(RuntimeError):
    """A command that could not do what it was asked, with nothing left to try."""


ERRORS = (
    CommandError,
    artifacts.ArtifactError,
    DeviceError,
    RecipeError,
    runner.StepError,
    SplitError,
    stores.StoreError,
    TreeError,
    vault.VaultError,
    OSError,
)


def _recipe_for(app: App) -> Recipe:
    if app.recipe is None:
        raise CommandError(f"{app.package} has no screen walk: nothing to back up or restore")
    return app.recipe


def _probe_action(kind: str, raw: str) -> Selector | Step:
    try:
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise CommandError(f"--{kind} {raw}: a JSON object")
        if kind == "tap":
            selector = parse_selector(body)
            if selector.empty:
                raise CommandError(f"--tap {raw} names nothing to match on")
            return selector
        step = parse_step(body)
        validate_step(step)
        # A probe has no app directory to contain file writes.
        if step.kind in ("capture", "pull", "push"):
            raise CommandError(f"--step {raw}: a probe cannot run {step.kind}, it writes files")
        return step
    except ValueError as error:
        raise CommandError(f"--{kind} {raw}: {error}") from error


def _device(serial: str | None, device: UiDevice | None = None) -> UiDevice:
    chosen = device if device is not None else Device(serial)
    chosen.unlock()
    return chosen


def list_recipes(store: stores.Store, out: TextIO | None = None) -> int:
    """List declarations and export status without a device or decryption key."""
    out = out or sys.stdout
    apps, errors = store.all()
    for app in apps:
        artifact = (app.recipe.artifact if app.recipe else "") or "-"
        print(
            f"{app.name:<24} {app.package:<32} {artifact:<20} {store.state_of(app)}",
            file=out,
        )
    root = store.data_root()
    print(f"secrets  {root}{'' if root.is_dir() else ' (missing)'}", file=out)
    for error in errors:
        print(f"error    {error}", file=out)
    return 1 if errors else 0


def probe(
    serial: str | None,
    launch: str = "",
    clear: bool = False,
    chain: Sequence[tuple[str, str]] = (),
    show_all: bool = False,
    out: TextIO | None = None,
    device: UiDevice | None = None,
) -> int:
    """Validate the entire chain before navigating to the requested screen."""
    stream: TextIO = out or sys.stdout
    if clear and not launch:
        raise CommandError("--clear needs --launch: there is nothing to stop first")
    prepared = [_probe_action(kind, raw) for kind, raw in chain]
    target = _device(serial, device)
    if launch:
        target.launch(launch, clear)
    worker = runner.Runner(target, Recipe())
    for argument in prepared:
        try:
            if isinstance(argument, Selector):
                runner.tap(target, argument)
                time.sleep(0.2)  # Let navigation start before the next dump.
            else:
                worker.step(argument)
        except TreeError:
            _print_screen(target, stream, failed=True)
            raise
    _print_screen(target, stream, show_all=show_all)
    return 0


def _run(device: UiDevice, recipe: Recipe, steps: list[Step], out: TextIO, trace: bool) -> None:
    try:
        runner.run(device, recipe, steps, trace=trace)
    except runner.StepError:
        _print_screen(device, out, failed=True)
        raise


def _print_screen(device: UiDevice, out: TextIO, *, failed=False, show_all=False) -> None:
    if failed:
        # Diagnostic reads must not mask the original step error.
        try:
            nodes = runner.dump(device)
        except DeviceError:
            return
        try:
            focus = device.focus()
        except DeviceError:
            focus = ""
        print("screen when it failed", file=out)
    else:
        focus = device.focus()
        nodes = runner.dump(device)
    rows = probe_rows(nodes, focus=focus, show_all=show_all)
    print(render_probe(focus, rows, unlabelled_clickable(nodes)), file=out, end="")


def backup(
    store: stores.Store,
    package: str,
    serial: str | None,
    out: TextIO | None = None,
    trace: bool = False,
    device: UiDevice | None = None,
) -> int:
    """Run a recipe's backup steps and report the digest of the stored bytes."""
    stream: TextIO = out or sys.stdout
    recipe = _recipe_for(store.load(package, decrypt_selectors=False))
    if not recipe.backup:
        raise CommandError(f"{package} has no backup flow")
    target = _device(serial, device)
    began = time.time()
    _run(target, recipe, recipe.backup, stream, trace)
    if not recipe.artifact:
        print(f"captured {recipe.capture_path()}", file=stream)
        return 0

    stored = recipe.artifact_path()
    if not stored.is_file():
        raise CommandError(f"the recipe finished but {stored} did not appear")
    # Pulls set a fresh mtime. Reject a stale artifact left by a skipped pull.
    modified = stored.stat().st_mtime
    if modified < began - 1:
        stamp = datetime.fromtimestamp(modified).isoformat()
        raise CommandError(f"{stored} was not written by this run (modtime {stamp})")
    # Hash what's on disk, without reopening the envelope or fingerprinting
    # private plaintext. Verify and restore compare the canonical content.
    with stored.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    print(f"artifact {stored}\nsha256   {digest}", file=stream)
    return 0


def setup(
    store: stores.Store,
    package: str,
    serial: str | None,
    out: TextIO | None = None,
    trace: bool = False,
    device: UiDevice | None = None,
) -> int:
    """Setup walks verify their own changes without a stored artifact."""
    stream: TextIO = out or sys.stdout
    recipe = _recipe_for(store.load(package))
    if not recipe.setup:
        raise CommandError(f"{package} has no setup walk")
    target = _device(serial, device)
    _run(target, recipe, recipe.setup, stream, trace)
    print(f"setup {package} ({len(recipe.setup)} steps)", file=stream)
    return 0


def verify(
    store: stores.Store,
    package: str,
    serial: str | None,
    out: TextIO | None = None,
    trace: bool = False,
    device: UiDevice | None = None,
) -> int:
    """Compare full state including the overlay, reporting only public values."""
    stream: TextIO = out or sys.stdout
    recipe = _recipe_for(store.load(package))
    if not recipe.artifact:
        raise CommandError(f"{package} is capture-only: there is no artifact to verify")
    target = _device(serial, device)

    want_state = stores.state_digest(recipe)
    want_public = stores.artifact_digest(recipe) if recipe.is_private else want_state
    with export_temp(target, recipe, stream, trace) as (got_state, temp):
        if got_state == want_state:
            print(f"same     {package} {want_public}", file=stream)
            return 0
        _report_drift(recipe, temp, want_public, stream, advise=True)
        raise CommandError(f"{package} differs from the stored state")


def _report_drift(
    recipe: Recipe,
    temp: stores.TemporaryExport,
    want_public: str,
    stream: TextIO,
    *,
    advise: bool = False,
) -> None:
    if recipe.is_private and recipe.package == publication.OBTAINIUM:
        try:
            publication.check_public_apps(
                recipe.artifact_path(), temp.artifact_path().read_bytes(), frozenset()
            )
        except publication.PublicationError:
            print(
                f"drift    {recipe.package} unclassified or invalid apps; diff withheld",
                file=stream,
            )
            return
    if temp.missing_private:
        # A renamed private entry may still be in the comparison file. Neither
        # its contents nor a fingerprint of that file belongs in the report.
        print(f"drift    {recipe.package} private entries missing on device", file=stream)
        return
    got_public = stores.artifact_digest(temp)
    if got_public == want_public:
        print(
            f"drift    {recipe.package} private values differ, public artifact unchanged ({want_public})",
            file=stream,
        )
        if advise:
            print(
                "run backup to record the new values, or restore --force to put the stored ones back",
                file=stream,
            )
    else:
        print(f"drift    {recipe.package} stored {want_public}, device {got_public}", file=stream)
        print(diff_artifacts(recipe, temp.artifact_path()), file=stream, end="")


def restore(
    store: stores.Store,
    package: str | App,
    serial: str | None,
    force: bool = False,
    out: TextIO | None = None,
    trace: bool = False,
    device: UiDevice | None = None,
    *,
    expected: tuple[str, str] | None = None,
) -> int:
    """Save divergent state for undo and refuse to overwrite it without force.

    Sync supplies a rechecked app and pins both digests. Push-only recipes
    cannot confirm a preflight or export anything for undo.
    """
    stream: TextIO = out or sys.stdout
    app = store.load(package) if isinstance(package, str) else package
    package = app.package
    recipe = _recipe_for(app)
    if not recipe.artifact or not recipe.restore:
        raise CommandError(f"{package} has no restore flow")
    stored = recipe.artifact_path()
    if not recipe.backup:
        if expected is not None:
            raise CommandError(f"{package} cannot confirm preflight without a backup flow")
        if not stored.is_file():
            raise CommandError(f"stored artifact {stored} does not exist")
        target = _device(serial, device)
        print(f"restoring {package} from {stored} (no export to compare against)", file=stream)
        _run(target, recipe, recipe.restore, stream, trace)
        print(f"restored {package} from {stored}", file=stream)
        return 0
    payload = stores.state_bytes(recipe)
    want_state = stores.content_digest(recipe, payload)
    if expected is not None and want_state != expected[0]:
        raise CommandError(f"{package} stored state changed since preflight")
    target = _device(serial, device)
    want_public = stores.artifact_digest(recipe) if recipe.is_private else want_state
    with export_temp(target, recipe, stream, trace) as (got_state, temp):
        if expected is not None and got_state != expected[1]:
            raise CommandError(f"{package} device state changed since preflight")
        if stores.state_bytes(recipe) != payload:
            raise CommandError(f"{package} stored state changed during device export")
        if got_state == want_state:
            print(f"already matches, nothing to restore ({package} {want_public})", file=stream)
            return 0
        _report_drift(recipe, temp, want_public, stream)

        if temp.raw is None:
            raise CommandError(f"{package} cannot restore without a full undo copy")
        undo = store.undo_path(app)
        # Even merging both stored halves loses redacted and omitted fields.
        stores.write_new_file(undo, temp.raw)
        print(f"undo copy: {undo}", file=stream)

        if not force:
            raise CommandError(
                f"{package} differs from the stored state; re-run with --force to overwrite it"
                f" (undo copy: {undo})"
            )
        # The import UI may take another long walk. Push only the exact bytes
        # we checked, not whatever files happen to exist when it reaches push.
        prepared = replace(
            recipe, blob_dir=temp.artifact_path().parent / "import", private=[], private_file=""
        )
        stores.write_new_file(prepared.artifact_path(), payload)
        _run(target, prepared, prepared.restore, stream, trace)

    # Import is asynchronous. A fresh export must confirm it took effect.
    with export_temp(target, recipe, stream, trace) as (after_state, _):
        if after_state != want_state:
            raise CommandError(
                f"{package} was imported but the device state still differs from the stored state"
                f" (undo copy: {undo})"
            )
    print(f"restored {package} from {stored}", file=stream)
    return 0


@contextmanager
def export_temp(
    device: UiDevice, recipe: Recipe, out: TextIO, trace: bool
) -> Iterator[tuple[str, stores.TemporaryExport]]:
    """Keep the live digest and plaintext export available only for the comparison."""
    temp = stores.TemporaryExport(**vars(recipe))
    temp.artifact = temp_artifact(recipe.artifact)
    # Redirect literal artifact targets too. Other local targets must never
    # resolve beside the original app file, even for an auxiliary pull.
    temp.backup = [
        replace(step, target=temp.artifact)
        if step.kind == "pull"
        and step.expand(recipe.artifact, recipe.package).target == recipe.artifact
        else step
        for step in recipe.backup
    ]
    with tempfile.TemporaryDirectory(prefix="uiu-verify-") as directory:
        temp.dir = temp.data_dir = temp.blob_dir = Path(directory)
        try:
            _run(device, temp, temp.backup, out, trace)
            yield stores.state_digest(temp), temp
        finally:
            temp.raw = None


def temp_artifact(artifact: str) -> str:
    """Keep the extension and add a marked stem, e.g. yamlauncher.verify-20261110T173000.json."""
    suffix = Path(artifact).suffix
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return f"{artifact.removesuffix(suffix)}.verify-{stamp}{suffix}"


def diff_artifacts(recipe: Recipe, fresh: Path) -> str:
    """Diff canonical text only. Hashes suffice for binary artifacts."""
    try:
        stored = vault.read(recipe, recipe.artifact_path())
        body = vault.read(recipe, fresh)
    except OSError:
        return ""
    if not _is_text(stored) or not _is_text(body):
        return ""
    old = artifacts.canonical(stored, recipe.volatile, recipe.sort, omit=recipe.omit)
    new = artifacts.canonical(body, recipe.volatile, recipe.sort, omit=recipe.omit)
    return artifacts.diff(old, new, recipe.artifact)


def _is_text(body: bytes) -> bool:
    if b"\x00" in body:
        return False
    try:
        body.decode()
    except UnicodeDecodeError:
        return False
    return True
