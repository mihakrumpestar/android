"""Ratings: the upstream list, its ETag cache, and the offline fallback."""

from dataclasses import dataclass, field

import pytest

from androidctl.ratings import UAD_BRANCH, UAD_URL, Rating, Ratings, RatingsError, load_ratings

LIST = (
    b'{"com.a":{"removal":"Recommended","list":"Oem","description":"An app.",'
    b'"dependencies":["com.b"],"neededBy":["com.c"]}}'
)


@dataclass
class Fetch:
    status: int
    body: bytes | None = None
    etag: str = ""
    error: Exception | None = None
    calls: list[tuple[str, str]] = field(default_factory=list)

    def __call__(self, url: str, etag: str) -> tuple[int, bytes | None, str]:
        self.calls.append((url, etag))
        if self.error is not None:
            raise self.error
        return self.status, self.body, self.etag


def test_revalidates_with_the_stored_etag(tmp_path):
    (tmp_path / "uad_lists.json").write_bytes(b'{"com.a":{"removal":"Recommended"}}')
    (tmp_path / "uad_lists.etag").write_text('"abc123"\n')
    fetch = Fetch(304)

    ratings = load_ratings(tmp_path, "https://example.test/uad_lists.json", fetch)

    assert fetch.calls == [("https://example.test/uad_lists.json", '"abc123"')]
    assert ratings.source == "revalidated"
    assert ratings.detail == ""
    assert ratings.by_package["com.a"].removal == "Recommended"


def test_fetches_and_caches_the_bytes_and_etag(tmp_path):
    fetch = Fetch(200, LIST, '"fresh"')

    ratings = load_ratings(tmp_path, "https://example.test/list", fetch)

    assert ratings.source == "fetched"
    assert ratings.detail == ""
    assert ratings.by_package["com.a"].dependencies == ("com.b",)
    assert ratings.by_package["com.a"].needed_by == ("com.c",)
    assert (tmp_path / "uad_lists.json").read_bytes() == LIST
    assert (tmp_path / "uad_lists.etag").read_text() == '"fresh"\n'


def test_a_response_without_an_etag_drops_the_stale_one(tmp_path):
    (tmp_path / "uad_lists.etag").write_text('"old"\n')

    ratings = load_ratings(tmp_path, "u", Fetch(200, LIST))

    assert ratings.source == "fetched"
    assert not (tmp_path / "uad_lists.etag").exists()


@pytest.mark.parametrize(
    "fetch, detail",
    [
        (Fetch(0, error=OSError("network unreachable")), "network unreachable"),
        (Fetch(500), "500 Internal Server Error"),
    ],
)
def test_fetch_failure_uses_the_cache(tmp_path, fetch, detail):
    (tmp_path / "uad_lists.json").write_bytes(b'{"com.a":{"removal":"Oem"}}')
    ratings = load_ratings(tmp_path, "u", fetch)
    assert ratings.source == "cache"
    assert ratings.detail == detail
    assert ratings.by_package["com.a"].removal == "Oem"


@pytest.mark.parametrize(
    "fetch, reason",
    [(Fetch(0, error=OSError("offline")), "offline"), (Fetch(304), "304"), (Fetch(500), "500")],
)
def test_fetch_failure_without_a_cache_fails(tmp_path, fetch, reason):
    with pytest.raises(RatingsError, match=reason):
        load_ratings(tmp_path, "u", fetch)


def test_rating_defaults_are_empty():
    assert Rating() == Rating(removal="", list="", description="", dependencies=(), needed_by=())


def test_header_shows_the_source_and_detail():
    assert str(Ratings({}, "fetched")) == "fetched"
    assert str(Ratings({}, "cache", "HTTP 500")) == "cache (HTTP 500)"


def test_url_tracks_a_branch_not_a_commit():
    # A pinned commit silently ages, and ratings are an input to a human
    # decision, so they must be current.
    assert f"/{UAD_BRANCH}/" in UAD_URL
    assert len(UAD_BRANCH) != 40
    assert UAD_URL.endswith("/resources/assets/uad_lists.json")
