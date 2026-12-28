import asyncio

from app.db import Database
from app.models import FetchResult
from app.providers.http import ProviderError
from app.resolver import (
    LINK_TYPES,
    LinkCandidate,
    Resolver,
    build_cache_key,
    detect_link_type,
    order_candidates,
    parse_quality,
    player_for_type,
)


class StubProvider:
    def __init__(self, links=None, error=None, delay=0.0):
        self.links = links or []
        self.error = error
        self.calls = 0

    async def resolve(self, target):
        self.calls += 1
        if self.error:
            raise self.error
        return list(self.links)


def link(url, quality="", **extra):
    data = {"url": url, "quality": quality, "server": "srv"}
    data.update(extra)
    return data


def test_link_type_detection_and_players():
    cases = {
        "https://cdn.test/master.m3u8?token=1": "hls",
        "https://cdn.test/video.mp4": "mp4",
        "https://cdn.test/manifest.mpd": "dash",
        "https://cdn.test/clip.webm": "webm",
        "https://megaplay.buzz/stream/s-2/1/sub": "embed",
        "https://www.youtube.com/watch?v=abc": "youtube",
        "https://youtu.be/abc": "youtube",
        "https://cdn.test/file.bin?id=1": "direct",
        "https://vidtube.site/stream/abc": "embed",
    }
    for url, expected in cases.items():
        assert detect_link_type(url) == expected, url
        assert player_for_type(expected) == ("webview" if expected in ("embed", "youtube") else "media3")
    assert set(LINK_TYPES) == {"hls", "mp4", "dash", "webm", "embed", "youtube", "direct"}


def test_quality_parsing_and_fallback_chain_order():
    assert parse_quality("1080p") == 1080
    assert parse_quality("4K HDR") == 2160
    assert parse_quality("720") == 720
    assert parse_quality("SUB HD-1") == 720
    assert parse_quality("") == 0

    # Candidates are gathered in provider order: primary source first, then the others.
    candidates = [
        LinkCandidate.from_dict("anikoto", link("https://a.test/1080.m3u8", "1080p")),
        LinkCandidate.from_dict("anikoto", link("https://a.test/480.m3u8", "480p")),
        LinkCandidate.from_dict("anikoto", link("https://www.youtube.com/watch?v=x")),
        LinkCandidate.from_dict("animegg", link("https://c.test/1080.mp4", "1080p")),
        LinkCandidate.from_dict("akwam", link("https://b.test/embed/1", "1080p", type="embed")),
        LinkCandidate.from_dict("akwam", link("https://b.test/720.mp4", "720p")),
    ]
    chain = order_candidates(candidates, "anikoto", "1080p")
    assert [c.url for c in chain] == [
        "https://a.test/1080.m3u8",   # primary source, best quality
        "https://a.test/480.m3u8",    # primary source, lower quality
        "https://c.test/1080.mp4",    # another source, best quality
        "https://b.test/720.mp4",     # another source, lower quality
        "https://www.youtube.com/watch?v=x",  # primary source embed/YouTube comes first among WebView fallbacks
        "https://b.test/embed/1",     # embed -> WebView last
    ]
    assert player_for_type(chain[0].type) == "media3"
    assert player_for_type(chain[-1].type) == "webview"


def test_resolver_fallback_records_failures_and_caches(db: Database):
    now = [1000.0]
    primary = StubProvider(
        links=[
            link("https://a.test/1080.mp4", "1080p"),
            link("https://a.test/720.mp4", "720p"),
        ]
    )
    secondary = StubProvider(links=[link("https://b.test/1080.mp4", "1080p")])
    broken = StubProvider(error=ProviderError("animegg: blocked by anti-bot challenge (HTTP 403)"))

    async def validator(candidate: LinkCandidate):
        if "1080.mp4" in candidate.url:
            return False, "HTTP 403 from CDN"
        return True, ""

    resolver = Resolver(
        {"anikoto": primary, "akwam": secondary, "animegg": broken},
        db=db,
        ttl=600,
        validator=validator,
        clock=lambda: now[0],
    )
    request = {"source": "anikoto", "url": "anikoto:watch/x/ep-1", "title": "One Piece"}

    result = asyncio.run(resolver.resolve(request))
    assert result["ok"] is True
    assert result["url"] == "https://a.test/720.mp4"
    assert result["source"] == "anikoto"
    assert result["player"] == "media3"
    assert result["cached"] is False
    assert result["expires_in"] == 600
    # Failures are recorded: provider failure + two broken 1080p links.
    failures = [a for a in result["attempts"] if not a["ok"]]
    assert any(a["stage"] == "provider" and a["provider"] == "animegg" and "blocked" in a["error"] for a in failures)
    assert sum(1 for a in failures if a["stage"] == "link" and "CDN" in (a.get("error") or "")) == 2
    # The chosen link is the lower quality of the primary source.
    assert result["url"] == "https://a.test/720.mp4"

    # Cached result is returned within the TTL without calling providers again.
    calls_before = primary.calls
    cached = asyncio.run(resolver.resolve(request))
    assert cached["cached"] is True
    assert cached["url"] == "https://a.test/720.mp4"
    assert primary.calls == calls_before

    # After the TTL the resolver runs again.
    now[0] += 601
    fresh = asyncio.run(resolver.resolve(request))
    assert fresh["cached"] is False
    assert primary.calls == calls_before + 1

    log = db.resolve_log_summary()
    assert log["total"] >= 2
    assert log["failed"] == 0


def test_resolver_falls_back_to_other_source_then_embed(db: Database):
    now = [5000.0]
    primary = StubProvider(links=[link("https://a.test/1080.mp4", "1080p", type="embed")])
    secondary = StubProvider(links=[link("https://b.test/720.mp4", "720p")])
    resolver = Resolver({"anikoto": primary, "akwam": secondary}, db=db, ttl=60, clock=lambda: now[0])

    result = asyncio.run(resolver.resolve({"source": "anikoto", "url": "anikoto:watch/x/ep-1", "title": "One Piece"}))
    assert result["ok"] is True
    assert result["source"] == "akwam"
    assert result["url"] == "https://b.test/720.mp4"
    assert result["player"] == "media3"

    # Only an embed link remains -> returned as a WebView fallback, never
    # "resolve in progress" forever.
    only_embed = StubProvider(links=[link("https://megaplay.buzz/stream/x", "1080p")])
    resolver2 = Resolver({"anikoto": only_embed}, db=db, ttl=60)
    embed_result = asyncio.run(resolver2.resolve({"source": "anikoto", "url": "anikoto:watch/x/ep-2"}))
    assert embed_result["ok"] is True
    assert embed_result["type"] == "embed"
    assert embed_result["player"] == "webview"
    assert embed_result["url"] == "https://megaplay.buzz/stream/x"
    assert embed_result["sources"][0]["playable"] is False


def test_resolver_all_fail_records_log_and_requires_input(db: Database):
    failing = StubProvider(error=ProviderError("anikoto: HTTP 500"))
    resolver = Resolver({"anikoto": failing, "akwam": StubProvider()}, db=db, ttl=60)
    result = asyncio.run(resolver.resolve({"source": "anikoto", "title": "One Piece", "episode": 1}))
    assert result["ok"] is False
    assert "all sources" in result["error"]
    assert all(not a["ok"] for a in result["attempts"])
    assert any("HTTP 500" in (a.get("error") or "") for a in result["attempts"])
    assert any(a.get("error") == "no links returned" for a in result["attempts"])
    assert db.resolve_log_summary()["failed"] == 1

    missing = asyncio.run(resolver.resolve({"source": "anikoto"}))
    assert missing["ok"] is False
    assert "required" in missing["error"]


def test_foreign_episode_reference_is_skipped_without_title(db: Database):
    primary = StubProvider(links=[link("https://a.test/1080.mp4", "1080p")])
    other = StubProvider(links=[link("https://b.test/1080.mp4", "1080p")])
    resolver = Resolver({"anikoto": primary, "akwam": other}, db=db, ttl=60)
    # Without a title, other sources must not receive an episode reference that belongs
    # to anikoto; they are skipped with a clear reason instead of querying wrong URLs.
    result = asyncio.run(resolver.resolve({"url": "anikoto:watch/x/ep-1"}))
    assert result["ok"] is True
    assert result["url"] == "https://a.test/1080.mp4"
    assert other.calls == 0

    from app.providers.base import BaseProvider

    class Dummy(BaseProvider):
        key = "akwam"

    import pytest

    with pytest.raises(ProviderError, match="another source"):
        asyncio.run(Dummy().resolve({"url": "anikoto:watch/x/ep-1"}))


def test_cache_key_normalizes_title_and_season():
    a = build_cache_key({"title": "One  Piece", "season": None, "episode": 1, "source": "anikoto"})
    b = build_cache_key({"title": "one piece", "season": 1, "episode": 1.0, "source": "ANIKOTO"})
    assert a == b
    c = build_cache_key({"title": "one piece", "season": 2, "episode": 1, "source": "anikoto"})
    assert a != c
