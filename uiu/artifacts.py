"""Match committed JSON bytes exactly: even formatting changes count as drift."""

from __future__ import annotations

import difflib
import hashlib
import io
import json
import lzma
import math
import re
import zipfile
import zlib
from collections.abc import Callable, Iterator, Sequence
from typing import Any

# The stored format also escapes HTML characters and JavaScript line separators.
_ESCAPES = {ord(char): f"\\u{ord(char):04x}" for char in "<>&\u2028\u2029"}
_SURROGATES = re.compile("[\ud800-\udfff]")


class ArtifactError(ValueError):
    """The export is not a readable artifact of the required format."""


def _escape(text: str) -> str:
    clean = _SURROGATES.sub("\ufffd", text)
    return json.dumps(clean, ensure_ascii=False).translate(_ESCAPES)


def _float(value: float) -> str:
    """Keep repr's shortest digits, but use fixed notation for [1e-6, 1e21)."""
    if not math.isfinite(value):
        raise ArtifactError(f"unsupported float: {value!r}")
    text = repr(value)
    if "e" not in text:
        return text.removesuffix(".0")
    if not 1e-6 <= abs(value) < 1e21:
        return text.replace("e-0", "e-")
    # Only small fractions and large integers need expansion. Formatting the
    # float itself as an integer would expose rounded binary digits.
    mantissa, _, exponent = text.partition("e")
    digits = mantissa.lstrip("-").replace(".", "")
    sign = "-" if value < 0 else ""
    power = int(exponent)
    if power < 0:
        return sign + "0." + "0" * (-power - 1) + digits
    return sign + digits + "0" * (power + 1 - len(digits))


def _encode(value: Any, out: list[str], indent: str | None, depth: int) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, str):
        out.append(_escape(value))
    elif isinstance(value, int):
        out.append(str(value))
    elif isinstance(value, float):
        out.append(_float(value))
    elif isinstance(value, (dict, list)):
        if isinstance(value, dict):
            for key in value:
                if not isinstance(key, str):
                    raise TypeError(f"object key must be a string, not {type(key).__name__}")
            brackets = "{}"
            entries = sorted(value.items())
        else:
            brackets = "[]"
            entries = ((None, item) for item in value)
        out.append(brackets[0])
        for index, (key, item) in enumerate(entries):
            if index:
                out.append(",")
            if indent is not None:
                out.append("\n" + indent * (depth + 1))
            if key is not None:
                out.append(_escape(key))
                out.append(": " if indent is not None else ":")
            _encode(item, out, indent, depth + 1)
        if value and indent is not None:
            out.append("\n" + indent * depth)
        out.append(brackets[1])
    else:
        raise TypeError(f"unsupported type: {type(value).__name__}")


def _compact(value: Any) -> str:
    out: list[str] = []
    _encode(value, out, None, 0)
    return "".join(out)


def dumps(value: Any) -> bytes:
    """Encode a value as the bytes a stored artifact holds."""
    out: list[str] = []
    _encode(value, out, " ", 0)
    return ("".join(out) + "\n").encode()


def _reject_constant(text: str) -> Any:
    raise ArtifactError(f"not JSON: {text}")


def _parse_float(text: str) -> float:
    value = float(text)
    if math.isinf(value):
        raise ArtifactError(f"number overflows float64: {text}")
    return value


def loads(body: bytes | str) -> Any:
    """Parse JSON strictly: NaN, Infinity and float overflow are errors."""
    return json.loads(body, parse_constant=_reject_constant, parse_float=_parse_float)


def fields_at(value: Any, path: Sequence[str]) -> Iterator[tuple[dict[str, Any], str]]:
    """Walk lists transparently. Yield only existing fields to avoid inventing drift."""
    if not path:
        return
    if isinstance(value, list):
        for item in value:
            yield from fields_at(item, path)
    elif isinstance(value, dict) and path[0] in value:
        if len(path) == 1:
            yield value, path[0]
        else:
            yield from fields_at(value[path[0]], path[1:])


def mask(value: Any, path: list[str]) -> None:
    for parent, key in fields_at(value, path):
        parent[key] = "<volatile>"


def remove(value: Any, path: list[str]) -> None:
    for parent, key in fields_at(value, path):
        del parent[key]


def zero(value: Any, path: list[str]) -> None:
    """Replace a value with the zero of its type, so a restore resets it."""
    for parent, key in fields_at(value, path):
        current = parent[key]
        if isinstance(current, bool):
            parent[key] = False
        elif isinstance(current, (int, float)):
            parent[key] = 0
        elif isinstance(current, str):
            parent[key] = ""
        elif isinstance(current, list):
            parent[key] = []
        elif isinstance(current, dict):
            parent[key] = {}


def sort_list(value: Any, path: list[str]) -> None:
    """Prefer stable IDs so changing an app's settings doesn't move its entry."""
    for parent, key in fields_at(value, path):
        items = parent[key]
        if isinstance(items, list):
            parent[key] = sorted(items, key=_list_key)


def _list_key(item: Any) -> tuple[int, str]:
    if isinstance(item, dict) and isinstance(item.get("id"), str):
        return (0, item["id"])
    return (1, _compact(item))


_ZIP_MAGIC = b"PK\x03\x04"


def validate_export(name: str, body: bytes) -> bytes | None:
    """Return the checked ZIP form so a digest need not decompress it twice."""
    if not name.lower().endswith(".zip") and not body.startswith(_ZIP_MAGIC):
        return None
    result = _zip_form(body)
    if result is None:
        raise ArtifactError("invalid ZIP export: expected readable files with valid CRCs")
    return result


def _zip_form(body: bytes) -> bytes | None:
    """Compare names, sizes and digests, ignoring ZIP metadata and member order."""
    if not body.startswith(_ZIP_MAGIC):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = archive.infolist()
            if not any(not info.is_dir() for info in members):
                return None
            lines = []
            for info in members:
                # Read by entry, not by name: duplicate names must not skip a CRC.
                with archive.open(info) as member:
                    digest = hashlib.file_digest(member, "sha256").hexdigest()
                    if member.tell() != info.file_size:
                        return None
                lines.append(f"{info.filename} {info.file_size} {digest}")
    except (
        zipfile.BadZipFile,
        EOFError,
        OSError,
        RuntimeError,
        ValueError,
        zlib.error,
        lzma.LZMAError,
    ):
        return None
    return ("zip\n" + "".join(f"{line}\n" for line in sorted(lines))).encode()


def _transform(
    body: bytes | str, *steps: tuple[Callable[[Any, list[str]], None], Sequence[str]]
) -> bytes:
    """Apply ordered JSON edits, preserving non-JSON exports byte for byte."""
    try:
        value = loads(body)
    except ValueError:
        return body.encode() if isinstance(body, str) else body
    for edit, fields in steps:
        for field in fields:
            edit(value, field.split("."))
    return dumps(value)


def canonical(
    body: bytes | str,
    volatile: list[str],
    sort_lists: list[str],
    *,
    omit: list[str] | tuple[str, ...] = (),
) -> bytes:
    """Comparison form: ZIP member digests or JSON with volatile fields masked."""
    raw = body.encode() if isinstance(body, str) else body
    zipped = _zip_form(raw)
    if zipped is not None:
        return zipped
    return _transform(raw, (remove, omit), (mask, volatile), (sort_list, sort_lists))


def normalize(
    body: bytes | str,
    omit: list[str] | tuple[str, ...],
    sort_lists: list[str],
) -> bytes:
    """Stored form: omit and sort without inserting comparison placeholders."""
    raw = body.encode() if isinstance(body, str) else body
    return _transform(raw, (remove, omit), (sort_list, sort_lists))


def redact(body: bytes | str, fields: list[str]) -> bytes:
    return _transform(body, (zero, fields))


def digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def diff(old: bytes, new: bytes, name: str) -> str:
    """A unified diff, or a note when the bytes are not text."""
    try:
        old_text = old.decode()
        new_text = new.decode()
    except UnicodeDecodeError:
        return f"binary artifacts differ: {digest(old)[:12]} -> {digest(new)[:12]}\n"
    return "".join(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{name}",
            tofile=f"b/{name}",
        )
    )
