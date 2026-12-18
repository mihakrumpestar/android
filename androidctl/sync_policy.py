"""Import explicit phone values without regenerating policy files or losing comments."""

import ast
import json
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from uiu import spec
from uiu.store import app_files

from . import profile
from .commands import CommandError, app_rows, merge_entries


def sources() -> dict[Path, bytes]:
    paths = [Path("policy/profile.conf"), *app_files()]
    if any(path.is_symlink() for path in paths):
        raise CommandError("sync requires regular policy files, not symlinks")
    return {path: path.read_bytes() for path in paths}


@dataclass
class Policy:
    """Keep declarations and their exact source bytes together for one preview."""

    before: dict[Path, bytes]
    rows: dict[Path, profile.Profile]
    apps: list[spec.App]

    @classmethod
    def parse(cls, before: dict[Path, bytes]):
        rows = {}
        apps = []
        for path, body in before.items():
            if path.suffix == ".conf":
                rows[path] = profile.parse(body.decode())
            else:
                app = spec.parse_source(path, body.decode())
                apps.append(app)
                rows[path] = app_rows(app)
        return cls(before, rows, apps)

    def select(self, keys: set[str]) -> profile.Profile:
        entries = merge_entries((str(path), rows) for path, rows in self.rows.items())
        if not keys:
            return entries
        unknown = keys - {profile.key(e) for e in entries}
        if unknown:
            raise CommandError("unknown keys: " + ", ".join(sorted(unknown)))
        return [e for e in entries if profile.key(e) in keys]

    def edits_for(self, changes: dict[str, str]) -> dict[Path, bytes]:
        """Only reparse changed files and require exactly the intended row changes."""
        result = {}
        pending = changes.copy()
        for path, rows in self.rows.items():
            if not pending:
                break
            edits = {e: pending.pop(profile.key(e)) for e in rows if profile.key(e) in pending}
            if not edits:
                continue
            body = self.before[path]
            updated = _settings(body, rows, edits) if path.suffix == ".conf" else _app(body, edits)
            expected = [replace(e, value=edits.get(e, e.value)) for e in rows]
            if Policy.parse({path: updated}).rows[path] != expected:
                raise CommandError(f"unexpected changes in {path}; refusing to write")
            result[path] = updated
        if pending:
            raise CommandError("declarations changed during sync; preview again")
        return result


def _settings(body: bytes, entries: profile.Profile, edits: dict[profile.Entry, str]) -> bytes:
    lines = body.splitlines(keepends=True)
    rows = (
        i
        for i, line in enumerate(lines)
        if line.strip() and not line.lstrip().startswith((b"#", b"["))
    )
    for i, entry in zip(rows, entries, strict=True):
        if (value := edits.get(entry)) is None:
            continue
        if any(c in value for c in '"\r\n\0'):
            raise CommandError(f"{profile.key(entry)} cannot be represented in profile.conf")
        prefix, _, suffix = lines[i].split(b'"', 2)
        lines[i] = b'"'.join((prefix, value.encode(), suffix))
    return b"".join(lines)


def _literal(call: ast.Call, entry: profile.Entry) -> ast.Constant:
    """Only direct app(..., permissions={name: (value, reason)}) and similar forms."""
    namespace = "doze" if entry.namespace == "deviceidle" else entry.namespace
    pair = next((kw.value for kw in call.keywords if kw.arg == namespace), None)
    if namespace in ("permissions", "appops") and isinstance(pair, ast.Dict):
        key = entry.key.partition(":")[2]
        matches = [
            v
            for k, v in zip(pair.keys, pair.values)
            if isinstance(k, ast.Constant) and k.value == key
        ]
        pair = matches[0] if len(matches) == 1 else None
    match pair:
        case ast.Tuple(elts=[ast.Constant() as value, _]):
            if value.value == entry.value and value.lineno == value.end_lineno:
                return value
    raise CommandError(f"{profile.key(entry)} is not a direct app value; edit it manually")


def _app(body: bytes, edits: dict[profile.Entry, str]) -> bytes:
    calls = []
    for node in ast.parse(body).body:
        match node:
            case ast.Assign(
                targets=[ast.Name(id="APP")], value=ast.Call(func=ast.Name(id="app")) as call
            ):
                calls.append(call)
    if len(calls) != 1:
        raise CommandError("cannot update a computed APP declaration")
    # AST offsets count UTF-8 bytes. Work backwards so earlier offsets stay valid.
    lines = body.splitlines(keepends=True)
    spans = [(_literal(calls[0], entry), value) for entry, value in edits.items()]
    for node, value in sorted(spans, key=lambda p: (p[0].lineno, p[0].col_offset), reverse=True):
        i = node.lineno - 1
        lines[i] = (
            lines[i][: node.col_offset]
            + json.dumps(value).encode()
            + lines[i][node.end_col_offset :]
        )
    return b"".join(lines)


def _replace(path: Path, expected: bytes, body: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        tmp = Path(staged.name)
        try:
            staged.write(body)
            staged.flush()
            os.fsync(staged.fileno())
            tmp.chmod(path.stat().st_mode & 0o777)
            if path.is_symlink() or path.read_bytes() != expected:
                raise CommandError(f"{path} changed during sync; preview again")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def publish(before: dict[Path, bytes], edits: dict[Path, bytes]) -> None:
    written = []
    try:
        for path, body in edits.items():
            _replace(path, before[path], body)
            written.append(path)
    except BaseException:
        for path in reversed(written):
            _replace(path, edits[path], before[path])
        raise
