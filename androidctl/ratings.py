"""Cache Universal Android Debloater ratings unchanged, revalidating via ETag.

Ratings inform a human decision, never automatic removal. Even a package
marked Recommended can be dangerous to disable.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# A pinned commit would silently age while the device keeps updating.
UAD_BRANCH = "main"

UAD_URL = (
    "https://raw.githubusercontent.com/Universal-Debloater-Alliance/"
    "universal-android-debloater-next-generation/" + UAD_BRANCH + "/resources/assets/uad_lists.json"
)

Fetcher = Callable[[str, str], tuple[int, bytes | None, str]]


class RatingsError(RuntimeError):
    """The list could not be fetched, cached, or parsed."""


@dataclass
class Rating:
    removal: str = ""
    list: str = ""
    description: str = ""
    dependencies: tuple[str, ...] = ()
    needed_by: tuple[str, ...] = ()


@dataclass
class Ratings:
    by_package: dict[str, Rating]
    source: str
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.source} ({self.detail})" if self.detail else self.source


def load_ratings(
    state_dir: Path | str, url: str = UAD_URL, fetch: Fetcher | None = None
) -> Ratings:
    """Keep reports useful offline when a cached copy exists."""
    state = Path(state_dir)
    cache_path = state / "uad_lists.json"
    etag_path = state / "uad_lists.etag"

    cached = _read_bytes(cache_path)
    stored_etag = _read_bytes(etag_path).decode("utf-8", "replace").rstrip("\r\n")

    fetcher = fetch or _fetch
    try:
        status, body, etag = fetcher(url, stored_etag if cached else "")
    except (RatingsError, OSError) as error:
        if cached:
            return _decode(cached, "cache", str(error))
        raise RatingsError(f"fetching upstream ratings: {error}") from error

    if status == 304:
        if not cached:
            raise RatingsError("upstream returned 304 but no cache exists")
        return _decode(cached, "revalidated")

    if status == 200:
        fresh = body or b""
        try:
            state.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(fresh)
        except OSError as error:
            raise RatingsError(f"caching ratings: {error}") from error
        try:
            if etag:
                etag_path.write_text(etag + "\n", encoding="utf-8")
            else:
                etag_path.unlink(missing_ok=True)
        except OSError:
            pass  # A missing ETag costs one full fetch next time, nothing more.
        return _decode(fresh, "fetched")

    reason = f"{status} {http.client.responses.get(status, '')}".strip()
    if cached:
        return _decode(cached, "cache", reason)
    raise RatingsError(f"upstream ratings: {reason}")


def _fetch(url: str, etag: str) -> tuple[int, bytes | None, str]:
    request = urllib.request.Request(url, method="GET")
    if etag:
        request.add_header("If-None-Match", etag)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read() if response.status == 200 else None
            return response.status, body, response.headers.get("ETag", "")
    except urllib.error.HTTPError as error:
        if error.code == 304:
            return 304, None, error.headers.get("ETag", "")
        return error.code, None, ""


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _decode(body: bytes, source: str, detail: str = "") -> Ratings:
    try:
        payload = json.loads(body)
    except ValueError as error:
        raise RatingsError(f"parsing upstream ratings: {error}") from error
    if not isinstance(payload, dict):
        raise RatingsError("parsing upstream ratings: expected an object")
    by_package: dict[str, Rating] = {}
    for name, entry in payload.items():
        if not isinstance(entry, dict):
            raise RatingsError(f"parsing upstream ratings: {name} is not an object")
        by_package[str(name)] = _rating(entry)
    return Ratings(by_package, source, detail)


def _rating(entry: dict[str, Any]) -> Rating:
    return Rating(
        removal=str(entry.get("removal") or ""),
        list=str(entry.get("list") or ""),
        description=str(entry.get("description") or ""),
        dependencies=_strings(entry.get("dependencies")),
        needed_by=_strings(entry.get("neededBy")),
    )


def _strings(value: Any) -> tuple[str, ...]:
    return tuple(map(str, value)) if isinstance(value, list) else ()
