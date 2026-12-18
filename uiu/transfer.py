"""Device export ownership, staging and import payloads."""

from __future__ import annotations

import os
import re
import stat
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from . import artifacts, publication, split, vault
from .device import DeviceError, UiDevice
from .recipe import Recipe, Step
from .store import StoreError, TemporaryExport, state_bytes

_DEVICE_ROOT = "/sdcard"
_DEVICE_NAME = re.compile(r"[A-Za-z0-9._ -]+")
_DEVICE_GLOB = re.compile(r"(?:[A-Za-z0-9._?*-]|\[[A-Za-z0-9._-]+\])+")


@dataclass(frozen=True)
class _DeviceEntry:
    mode: int
    modified: int


@dataclass
class _NewestExport:
    baseline: set[str]
    claimed: str | None = None
    # Do not retry attribution after a successful cleanup or an unsafe result.
    finished: bool = False


def _walk_steps(steps: Iterable[Step]) -> Iterator[Step]:
    for step in steps:
        yield step
        if step.kind == "if_absent":
            yield from _walk_steps(step.steps)


def _exact_device_file(path: str) -> bool:
    root = _DEVICE_ROOT + "/"
    return path.startswith(root) and all(
        name not in (".", "..") and _DEVICE_NAME.fullmatch(name)
        for name in path[len(root) :].split("/")
    )


def _newest_parts(pattern: str) -> tuple[str, str]:
    directory, _, basename = pattern.rpartition("/")
    if (
        (directory != _DEVICE_ROOT and not _exact_device_file(directory))
        or basename in (".", "..")
        or not _DEVICE_GLOB.fullmatch(basename)
    ):
        raise DeviceError(
            f"newest export {pattern!r} needs a literal directory and safe basename glob"
            f" under {_DEVICE_ROOT}"
        )
    return directory, basename


def export_paths(steps: list[Step], recipe: Recipe) -> list[str]:
    """Skip newest globs: only a single new match can be attributed to the run."""
    paths = []
    for step in _walk_steps(steps):
        if step.kind == "pull" and not step.newest:
            paths.append(step.expand(recipe.artifact, recipe.package).source)
        elif step.kind == "push":
            paths.append(step.expand(recipe.artifact, recipe.package).target)
    return paths


def merge_file(recipe: Recipe) -> bytes:
    """Reconstruct an import payload, including any encrypted private entries."""
    try:
        return state_bytes(recipe)
    except StoreError as error:
        raise DeviceError(str(error)) from error


class Transfers:
    def __init__(self, device: UiDevice, recipe: Recipe):
        self.device = device
        self.recipe = recipe
        # Stage privately so the final path never holds a partial or raw export.
        self.tmp: Path | None = None
        self.started = 0  # Device clock, in seconds.
        self._newest: dict[str, _NewestExport] = {}
        self._pulls = 0

    def reserve_exports(self, steps: list[Step]) -> list[str]:
        """Check all fixed paths before starting, without touching an existing entry."""
        paths = list(dict.fromkeys(export_paths(steps, self.recipe)))
        for path in paths:
            if not _exact_device_file(path):
                raise DeviceError(f'export path "{path}" is not an exact file under {_DEVICE_ROOT}')
        for path in paths:
            if self.device_entry(path) is not None:
                raise DeviceError(
                    f"device export path {path} already exists; move it before running"
                )
        return paths

    def device_entry(self, path: str) -> _DeviceEntry | None:
        # /sdcard is itself an Android alias. Below it, do not follow a link
        # or descend through a non-directory, even for an apparently absent leaf.
        for parent in reversed(PurePosixPath(path).parents):
            directory = str(parent)
            if directory in ("/", _DEVICE_ROOT):
                continue
            entry = self._device_lstat(directory)
            if entry is None:
                return None
            if not stat.S_ISDIR(entry.mode):
                raise DeviceError(f"device path parent {directory} is not a real directory")
        return self._device_lstat(path)

    def _device_lstat(self, path: str) -> _DeviceEntry | None:
        # Unlike `test -e`, stat without -L sees dangling symlinks and reports
        # lookup errors. Only ENOENT from stat can establish absence.
        result = self.device.shell(["env", "LC_ALL=C", "stat", "-c", "%f %Y", "--", path])
        output = result.output.strip()
        if result.ok and (match := re.fullmatch(r"([a-fA-F0-9]+) (-?[0-9]+)", output)):
            return _DeviceEntry(int(match[1], 16), int(match[2]))
        absent = (f"stat: {path}", f"stat: '{path}'")
        if not result.ok and any(
            output == prefix + ": No such file or directory" for prefix in absent
        ):
            return None
        detail = output or f"stat exited {result.code} without a file record"
        raise DeviceError(f"checking device path {path}: {detail}")

    def remove_export(self, path: str) -> None:
        if not _exact_device_file(path):
            raise DeviceError(f"not an exact file under {_DEVICE_ROOT}")
        entry = self.device_entry(path)
        if entry is None:
            return
        if not stat.S_ISREG(entry.mode):
            raise DeviceError("refusing to remove a non-regular file")
        result = self.device.shell(["rm", "-f", "--", path])
        if not result.ok:
            raise DeviceError(result.output.strip() or f"rm exited {result.code}")
        if self.device_entry(path) is not None:
            raise DeviceError("still exists after rm")

    def clear_exports(self, paths: list[str], cause: BaseException | None = None) -> None:
        failures = []
        pending = [pattern for pattern, watch in self._newest.items() if not watch.finished]
        for targets, remove in ((paths, self.remove_export), (pending, self.remove_newest_export)):
            for path in targets:
                try:
                    remove(path)
                except (DeviceError, KeyboardInterrupt) as error:
                    failures.append(f"{path}: {str(error) or 'cleanup interrupted'}")
        if failures:
            raise DeviceError("device file cleanup failed: " + "; ".join(failures)) from cause

    def reserve_newest_exports(self, steps: list[Step]) -> None:
        patterns = []
        for step in _walk_steps(steps):
            if step.kind != "pull" or not step.newest:
                continue
            pattern = step.expand(self.recipe.artifact, self.recipe.package).source
            _newest_parts(pattern)
            if pattern in patterns:
                raise DeviceError(f"newest export glob {pattern} is used twice in one walk")
            patterns.append(pattern)
        if patterns:
            self.started = self.device.device_clock()
            self._newest = {
                pattern: _NewestExport(self._newest_matches(pattern)) for pattern in patterns
            }

    def _newest_matches(self, pattern: str) -> set[str]:
        directory, basename = _newest_parts(pattern)
        command = ["find"]
        if directory == _DEVICE_ROOT:
            # /sdcard is a symlink on Android; follow only this starting alias.
            command.append("-H")
        else:
            entry = self.device_entry(directory)
            if entry is None:
                return set()
            if not stat.S_ISDIR(entry.mode):
                raise DeviceError(f"newest export directory {directory} is not a real directory")
        result = self.device.shell(
            [*command, directory, "-mindepth", "1", "-maxdepth", "1", "-name", basename, "-print0"]
        )
        if not result.ok:
            raise DeviceError(f"listing {pattern}: {result.output.strip() or result.code}")
        if not result.output:
            return set()
        paths = set(result.output.split("\0")[:-1])
        if not result.output.endswith("\0") or any(
            path.rpartition("/")[0] != directory
            or not fnmatchcase(path.rpartition("/")[2], basename)
            for path in paths
        ):
            raise DeviceError(f"unexpected listing for newest export {pattern}")
        return paths

    def _owned_newest(self, pattern: str) -> str | None:
        watch = self._newest.get(pattern)
        if watch is None or watch.finished:
            raise DeviceError(f"newest export {pattern} is not reserved")
        try:
            new = self._newest_matches(pattern) - watch.baseline
            if len(new) > 1:
                raise DeviceError(f"multiple new files match {pattern}; leaving them untouched")
            if not new:
                if watch.claimed is not None and self.device_entry(watch.claimed) is not None:
                    raise DeviceError(f"cannot confirm that {watch.claimed} is gone")
                return None
            path = next(iter(new))
            if not _exact_device_file(path) or watch.claimed not in (None, path):
                raise DeviceError(f"cannot attribute newest export {path} to this run")
            entry = self.device_entry(path)
            if entry is None:
                return None
            if not stat.S_ISREG(entry.mode):
                raise DeviceError(f"newest export {path} is not a regular file")
            if entry.modified < self.started:
                if watch.claimed is not None:
                    raise DeviceError(f"newest export {path} no longer matches its attribution")
                return None
            watch.claimed = path
            return path
        except DeviceError:
            watch.finished = True
            raise

    def remove_newest_export(self, pattern: str) -> None:
        path = self._owned_newest(pattern)
        try:
            if path is not None:
                self.remove_export(path)
        except DeviceError:
            self._newest[pattern].finished = True
            raise
        self._newest[pattern].finished = True

    def _pull(self, step: Step) -> None:
        final = self.local_path(step.target)
        remote = self.newest(step.source) if step.newest else step.source
        if not step.newest:
            self.await_file(remote)
        # A failed split must not leave the raw export in the committed tree.
        self._pulls += 1
        staged = self.staging() / f"{self._pulls}-{final.name}"
        self.fetch(remote, staged)
        if step.newest:
            try:
                self.remove_newest_export(step.source)
            except DeviceError as error:
                raise DeviceError(f"device file cleanup failed: {error}") from error
        body = staged.read_bytes()
        recipe = self.recipe
        comparison = recipe if isinstance(recipe, TemporaryExport) else None
        if comparison is not None:
            if final != recipe.artifact_path():
                # Extra pulls cannot contribute to the comparison or its overlay.
                return
            comparison.raw = body
        if recipe.redact:
            body = artifacts.redact(body, recipe.redact)
        if recipe.omit or recipe.sort:
            body = artifacts.normalize(body, recipe.omit, recipe.sort)
        overlay = None
        if recipe.is_private:
            if not recipe.private:
                raise DeviceError(
                    "the recipe declares a private file but its selectors were not loaded;"
                    " publishing this export would leak every value it hides"
                )
            result = split.split_export(body, recipe.private, allow_missing=comparison is not None)
            if comparison is not None:
                comparison.missing_private = result.missing_private
            body, overlay = result.public, result.private
            if recipe.omit or recipe.sort:
                overlay = artifacts.normalize(overlay, recipe.omit, recipe.sort)
            for field in result.unmatched:
                # Apps may omit guarded fields, but a typo looks the same. Warn either way.
                warning = f"warning: private field {field} matches nothing in this export"
                print(warning, file=sys.stderr)
        publication.publish(recipe, final, body, overlay)

    def staging(self) -> Path:
        if self.tmp is None:
            raise DeviceError(
                "this run has no staging directory; pulls need one that is not the tree"
            )
        return self.tmp

    def fetch(self, remote: str, local: Path) -> None:
        """Recheck the remote size after pulling to catch short and mid-write copies.

        A pull once reported success with an empty file: the app had created its
        export but not flushed it, even though its size held steady for one poll.
        """
        size = -1
        copied = 0
        for _ in range(4):
            self.device.pull(remote, local)
            size = self.size_of(remote)
            copied = local.stat().st_size if local.exists() else 0
            if size > 0 and copied == size:
                return
            time.sleep(0.4)
        raise DeviceError(f"pulled {copied} of {size} bytes from {remote} after 4 attempts")

    def _push(self, step: Step) -> None:
        local = self.local_path(step.source)
        self.device.push(self.pushable(local), step.target)

    def local_path(self, path: str) -> Path:
        """Only the artifact lives in the blob directory. Payloads live beside app.py."""
        if path.startswith("/"):
            raise DeviceError(
                f"{path} is absolute; a local path is relative to the app file or the export root"
            )
        if path == self.recipe.artifact:
            if self.recipe.blob_dir is None:
                raise DeviceError(f"{path} needs the app's blob directory")
            return self.recipe.artifact_path()
        if self.recipe.dir is None:
            raise DeviceError(f"{path} is a payload but this recipe has no app directory")
        return self.recipe.dir / path

    def pushable(self, local: Path) -> Path:
        """Stage plaintext so the phone never receives an envelope.

        Only the artifact needs its overlay merged back; pushing the zeroed half
        would reset the phone to blanks.
        """
        artifact = local == self.recipe.artifact_path()
        covered = self.recipe.vault is not None and self.recipe.vault.covers(local)
        if not covered and not (artifact and self.recipe.is_private):
            return local
        body = merge_file(self.recipe) if artifact else vault.read(self.recipe, local)
        out = self.staging() / ("push-" + local.name)
        out.write_bytes(body)
        os.chmod(out, 0o600)
        return out

    def await_file(self, path: str) -> None:
        self.await_ready(path, time.monotonic() + 15)

    def size_of(self, path: str) -> int:
        result = self.device.shell(["stat", "-c", "%s", path])
        if not result.ok:
            return -1
        try:
            return int(result.output.strip())
        except ValueError:
            return -1

    def await_ready(self, path: str, deadline: float) -> None:
        """Wait for a stable, nonzero size: creation doesn't imply writing is done."""
        last = -1
        while True:
            size = self.size_of(path)
            if size > 0 and size == last:
                return
            last = size
            if time.monotonic() > deadline:
                raise DeviceError(f"{path} was still being written when the wait ran out")
            time.sleep(0.15)

    def newest(self, pattern: str) -> str:
        """Wait for the one fresh, previously absent file this run may claim."""
        deadline = time.monotonic() + 30
        while True:
            path = self._owned_newest(pattern)
            if path is not None:
                self.await_ready(path, deadline)
                return path
            if time.monotonic() > deadline:
                raise DeviceError(f"no file matching {pattern} appeared within 30s")
            time.sleep(0.25)
