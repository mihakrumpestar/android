"""Validate, seal and atomically replace host exports and captures."""

import os
import tempfile
from contextlib import ExitStack
from pathlib import Path

from . import artifacts, split, vault
from .device import DeviceError
from .recipe import Recipe
from .store import TemporaryExport, present_fields

OBTAINIUM = "dev.imranr.obtainium"


class PublicationError(ValueError):
    """Safe to show in a sync summary without revealing any identities."""


def _ids(body: bytes) -> set[str]:
    data = artifacts.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("apps"), list):
        raise PublicationError("expected an Obtainium app list")
    ids = set()
    for row in data["apps"]:
        name = split.identity(row, "id")
        if not name.strip() or name in ids:
            raise PublicationError("invalid or duplicate Obtainium app ID")
        ids.add(name)
    return ids


def check_public_apps(final: Path, body: bytes, allowed: frozenset[str]) -> None:
    known = _ids(final.read_bytes()) if final.exists() else set()
    unclassified = _ids(body) - known - allowed
    if unclassified:
        raise PublicationError(
            f"{len(unclassified)} unclassified apps; update private selectors or "
            "approve each public ID with uv run androidctl sync --from-phone "
            f"--app {OBTAINIUM} --allow-public-app ID"
        )


def publish(
    recipe: Recipe,
    final: Path,
    body: bytes,
    overlay: bytes | None,
    *,
    verify_seal: bool = False,
    allowed: frozenset[str] = frozenset(),
) -> None:
    """Publish the overlay first, rolling it back if the artifact rename fails."""
    artifacts.validate_export(final.name, body)
    temporary = isinstance(recipe, TemporaryExport)
    if recipe.is_private:
        if not recipe.private or overlay is None:
            raise DeviceError("private publication requires loaded selectors and an overlay")
        if any(split.parse_selection(name).keyed for name in recipe.private):
            split.merge_export(body, overlay, present_fields(recipe))
        if not temporary and recipe.package == OBTAINIUM:
            check_public_apps(final, body, allowed)

    with ExitStack() as cleanup:

        def prepare(path: Path, plaintext: bytes, mode: int) -> Path:
            path.parent.mkdir(parents=True, exist_ok=True)
            staged = _stage(path, vault.write(recipe, path, plaintext), mode)
            cleanup.callback(staged.unlink, missing_ok=True)
            check = verify_seal and recipe.vault and recipe.vault.covers(path)
            if check and vault.read(recipe, staged) != plaintext:
                raise vault.VaultError(f"staged envelope for {path} failed verification")
            return staged

        staged = prepare(final, body, 0o600 if temporary else 0o644)
        if overlay is None:
            os.replace(staged, final)
            return
        path = recipe.private_path()
        private = prepare(path, overlay, 0o600)
        _replace_pair(final, staged, path, private)


def _replace_pair(final: Path, staged: Path, path: Path, private: Path) -> None:
    # Keep the original stored bytes recoverable until both renames succeed.
    previous = _stage(path, path.read_bytes(), 0o600) if path.exists() else None
    try:
        os.replace(private, path)
        try:
            os.replace(staged, final)
        except BaseException:
            if previous is None:
                path.unlink()
            else:
                recovery, previous = previous, None
                try:
                    os.replace(recovery, path)
                except OSError as error:
                    raise DeviceError(
                        f"overlay rollback failed; recover {path} from {recovery}"
                    ) from error
            raise
    finally:
        if previous is not None:
            previous.unlink(missing_ok=True)


def _stage(path: Path, body: bytes, mode: int) -> Path:
    """Write `body` to a temporary file beside `path`, fsynced and chmodded."""
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    staged = Path(temporary)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(body)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(staged, mode)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged


def write_capture(recipe: Recipe, path: Path, body: bytes) -> None:
    """Stage a capture like an export so a crash cannot truncate an envelope."""
    staged = _stage(path, vault.write(recipe, path, body), 0o644)
    try:
        os.replace(staged, path)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
