"""Decode the device's store-specific output without running any commands."""

from __future__ import annotations

import re
from collections.abc import Iterator

from .profile_types import ProfileError, State, _q

_LINK_HANDLING_RE = re.compile(r"Verification link handling allowed: (true|false)")

# The device prints either the token or its numeric code.
_DOMAIN_CODES = {"none": "0", "verified": "1", "approved": "2", "denied": "3"}
_DOMAIN_CODES.update({code: code for code in _DOMAIN_CODES.values()})

# (number printed, bucket name, state) from `am get-standby-bucket`.
_STANDBY_BUCKETS: tuple[tuple[str, str, State], ...] = (
    ("5", "exempted", State.IMPLICIT),
    ("10", "active", State.EXPLICIT),
    ("20", "working_set", State.EXPLICIT),
    ("30", "frequent", State.EXPLICIT),
    ("40", "rare", State.EXPLICIT),
    ("45", "restricted", State.EXPLICIT),
    ("50", "never", State.EXPLICIT),
)


def _kv_value(out: str) -> tuple[str, State]:
    """Both stores print `null` for a key that was never written."""
    value = out.strip()
    return ("", State.UNSET) if value == "null" else (value, State.EXPLICIT)


def _indented(out: str) -> Iterator[tuple[int, str]]:
    for raw in out.split("\n"):
        if line := raw.strip():
            yield len(raw) - len(raw.lstrip(" \t")), line


def _parse_permission(out: str, permission: str) -> tuple[str, State]:
    """Ignore other users and install permissions, which `pm grant` cannot change."""
    header = -1
    runtime = False
    for indent, trimmed in _indented(out):
        if header < 0 or indent <= header:
            # Domain verification may have its own earlier User 0 block.
            header = indent if trimmed.startswith("User 0:") else -1
            runtime = False
        elif trimmed == "runtime permissions:":
            runtime = True
        elif runtime:
            name, _, rest = trimmed.partition(":")
            if name != permission:
                continue
            value = rest.strip().partition(",")[0]
            if value == "granted=true":
                return "granted", State.EXPLICIT
            if value == "granted=false":
                return "revoked", State.EXPLICIT
    # A missing permission must not make a silent no-op look like a revoke.
    return "", State.UNSET


def _parse_app_op(out: str, op: str) -> tuple[str, State]:
    fallback = ""
    for raw in out.split("\n"):
        name, separator, mode = raw.strip().removeprefix("Uid mode:").partition(":")
        if not separator:
            continue
        if name.strip() == "Default mode":
            fallback = fallback or mode.strip()
        elif name.strip() == op:
            return mode.partition(";")[0].strip(), State.EXPLICIT
    return (fallback, State.IMPLICIT) if fallback else ("", State.UNSET)


def _parse_role(out: str) -> str:
    """An unheld role prints one empty line, an explicit empty value."""
    return ",".join(holder.strip() for holder in out.split(";") if holder.strip())


def _parse_device_idle(out: str, package: str) -> tuple[str, State]:
    excidle = False
    for line in out.split("\n"):
        fields = line.strip().split(",")
        if len(fields) < 2 or fields[1] != package:
            continue
        if fields[0] == "user":
            return "allow", State.EXPLICIT
        if fields[0] == "system-excidle":
            excidle = True
    if excidle:
        return "allow", State.IMPLICIT
    return "ignore", State.EXPLICIT


def _parse_standby(out: str) -> tuple[str, State]:
    number = out.strip()
    for bucket_number, name, state in _STANDBY_BUCKETS:
        if bucket_number == number:
            return name, state
    raise ProfileError(f"unexpected standby bucket {_q(number)}")


def _parse_locales(out: str) -> str:
    """`Unknown package ...` exits 0 but is not an empty locale list."""
    body = out.strip()
    if body.startswith("Unknown package "):
        raise ProfileError(body)
    start = body.find("[")
    end = body.rfind("]")
    if start < 0 or end <= start:
        raise ProfileError(f"unexpected locale output {_q(body)}")
    return body[start + 1 : end].strip()


def _parse_app_links(out: str) -> tuple[str, State]:
    match = _LINK_HANDLING_RE.search(out)
    if match is None:
        return "", State.UNSET
    return ("allowed" if match.group(1) == "true" else "disallowed"), State.EXPLICIT


def _block(out: str, title: str) -> Iterator[str]:
    """The indented lines under the first matching app-links header."""
    header = -1
    for indent, trimmed in _indented(out):
        if header < 0:
            if trimmed.startswith(title):
                header = indent
            continue
        if indent <= header:
            break
        yield trimmed


def _parse_domain_state(out: str, domain: str) -> tuple[str, State]:
    """A token outside the writable table is determined by the platform."""
    for trimmed in _block(out, "Domain verification state:"):
        name, separator, token = trimmed.partition(":")
        if not separator or name.strip() != domain:
            continue
        token = token.strip()
        return token, State.EXPLICIT if token in _DOMAIN_CODES else State.IMPLICIT
    # The block lists every declared domain; a missing one is not `none`.
    return "", State.UNSET


def _parse_selection_state(out: str, domain: str) -> tuple[str, State]:
    """Read the Selection state block, where Enabled and Disabled head the lists."""
    selection = ""
    for trimmed in _block(out, "Selection state:"):
        if trimmed in ("Enabled:", "Disabled:"):
            selection = trimmed[:-1].lower()
        elif trimmed.endswith(":"):
            break
        elif selection and trimmed == domain:
            return selection, State.EXPLICIT
    return "", State.UNSET
