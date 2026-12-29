import asyncio
import json

import pytest

from app.providers.akwam import AkwamProvider
from app.providers.anikoto import AnikotoProvider, vrf_encrypt
from app.providers.animegg import AnimeGGProvider, fix_js_json
from app.providers.http import ProviderBlocked, ProviderError
from app.providers.registry import PROVIDER_NAMES, build_providers


class FakeHttp:
    """Route by first matching substring. Values: (status, text) or Exception."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, headers=None):
        self.calls.append((url, headers or {}))
        for key, value in self.routes.items():
            if key.lower() in url.lower():
                if isinstance(value, Exception):
                    raise value
                status, text = value
                return status, text, url
        return 404, "not found", url


# ------------------------------------------------------------------ Anikoto

ANIKOTO_LIST = """
<div class="ani items">
  <div class="item ">
    <div class="ani poster tip" data-tip="5233">
      <a href="https://anikototv.bz/watch/one-room-fcurj/ep-1"><img src="https://cdn.test/one.jpg" alt="One Room"></a>
      <a class="name d-title" href="https://anikototv.bz/watch/one-room-fcurj/ep-1">One Room</a>
    </div>
  </div>
</div>
"""
ANIKOTO_DETAIL = """
<html><body><h1 class="title">One Room</h1><div data-id="5233" class="detail"></div>
<p class="description">Short anime.</p><a href="/genre/comedy">Comedy</a></body></html>
"""
ANIKOTO_EPISODES = {
    "status": 200,
    "result": (
        "<div class='episodes'><ul>"
        "<li><a data-num='1' data-ids='TOKEN1'>Episode 1</a></li>"
        "<li><a data-num='2' data-ids='TOKEN2'>Episode 2</a></li>"
        "</ul></div>"
    ),
}
ANIKOTO_SERVERS = {
    "status": 200,
    "result": (
        "<div class='servers'><div class='type' data-type='sub'><ul>"
        "<li data-link-id='L1'>Vidstream-2</li>"
        "</ul></div></div>"
    ),
}


def anikoto_http():
    return FakeHttp(
        {
            "/filter?keyword=one": (200, ANIKOTO_LIST),
            "/most-viewed/": (200, ANIKOTO_LIST),
            "/latest-updated/": (200, ANIKOTO_LIST),
            "/ajax/episode/list/5233": (200, json.dumps(ANIKOTO_EPISODES)),
            "/ajax/server/list?servers=TOKEN1": (200, json.dumps(ANIKOTO_SERVERS)),
            "/ajax/server?get=L1": (200, json.dumps({"status": 200, "result": {"url": "https://megaplay.buzz/stream/s-2/1/sub"}})),
            "megaplay.buzz": (200, '<div id="megaplay-player" data-id="123"></div>'),
            "/stream/getSources?id=123": (200, json.dumps({"enc": "ENC"})),
            "enc-dec.app": (200, json.dumps({"result": {"file": "https://cdn.test/1080.m3u8"}})),
            "/watch/one-room-fcurj": (200, ANIKOTO_DETAIL),
        }
    )


def test_anikoto_search_details_episodes_links():
    provider = AnikotoProvider(http=anikoto_http())
    found = asyncio.run(provider.search("one"))
    assert found and found[0]["id"] == "anikoto:watch/one-room-fcurj"
    assert found[0]["title"] == "One Room"
    assert found[0]["poster"] == "https://cdn.test/one.jpg"

    details = asyncio.run(provider.details("watch/one-room-fcurj"))
    assert details["title"] == "One Room"
    assert details["meta"]["anikoto_id"] == "5233"
    assert details["genres"] == ["Comedy"]

    episodes = asyncio.run(provider.episodes("watch/one-room-fcurj"))
    assert [e["label"] for e in episodes] == ["S01E01", "S01E02"]
    assert episodes[0]["url"] == "anikoto:watch/one-room-fcurj/ep-1"

    links = asyncio.run(provider.links("anikoto:watch/one-room-fcurj/ep-1"))
    assert len(links) == 1
    assert links[0]["type"] == "embed"
    assert links[0]["server"] == "Vidstream-2"
    assert links[0]["quality"] == "SUB Vidstream-2"
    assert links[0]["headers"]["Referer"] == "https://anikototv.bz/"


def test_anikoto_vrf_is_deterministic_and_url_safe():
    token = vrf_encrypt("5233")
    assert token == vrf_encrypt("5233")
    assert token != vrf_encrypt("5234")
    assert all(ch.isalnum() or ch in "-_%" for ch in token)
    assert vrf_encrypt("one piece") != token


def test_anikoto_blocked_reports_reason():
    provider = AnikotoProvider(http=FakeHttp({"/filter": (403, "<html><title>Just a moment...</title></html>")}))
    with pytest.raises(ProviderBlocked) as info:
        asyncio.run(provider.search("one"))
    assert "blocked" in str(info.value)


# ------------------------------------------------------------------ AnimeGG

ANIMEGG_SEARCH = """
<a href="/series/one-piece" class="mse">
  <div class="media"><img src="https://img.test/op.jpg" class="media-object">
  <div class="media-body"><div class="first"><h2>One Piece</h2></div></div></div>
</a>
"""
ANIMEGG_POPULAR = """
<div class="fea"><img src="https://img.test/p.jpg"><div class="rightpop"><a href="/series/naruto">Naruto</a></div></div>
"""
ANIMEGG_DETAIL = """
<html><body><div class="media"><img class="media-object" src="https://img.test/op.jpg"></div>
<div class="media-body"><h1>One Piece</h1></div>
<p class="ptext">Pirate story.</p>
<div class="tagscat"><a>Action</a><a>Adventure</a></div>
<span class="infoami"><span>Status: Ongoing</span></span>
<div class="newmanga"><ul>
<li><div><a class="anm_det_pop" href="/one-piece-episode-2"><strong>2</strong></a><span class="anititle">Episode 2</span></div></li>
<li><div><a class="anm_det_pop" href="/one-piece-episode-1"><strong>1</strong></a><span class="anititle">Episode 1</span></div></li>
</ul></div></body></html>
"""
ANIMEGG_EPISODE = '<html><body><iframe src="/embed/147203"></iframe></body></html>'
ANIMEGG_EMBED = r"""
<html><script>
var videoSources = [{file: "/play/550872/video.mp4?for=1", label: "480p"}, {file: "https://cdn.test/1080.mp4", label: "1080p"}];
</script></html>
"""


def animegg_http():
    return FakeHttp(
        {
            "/search/?q=one": (200, ANIMEGG_SEARCH),
            "/popular-series?sortBy=hits": (200, ANIMEGG_POPULAR),
            "/popular-series?sortBy=createdAt": (200, ANIMEGG_POPULAR),
            "/one-piece-episode-1": (200, ANIMEGG_EPISODE),
            "/embed/147203": (200, ANIMEGG_EMBED),
            "/series/one-piece": (200, ANIMEGG_DETAIL),
        }
    )


def test_animegg_full_flow():
    provider = AnimeGGProvider(http=animegg_http())
    found = asyncio.run(provider.search("one"))
    assert found[0]["id"] == "animegg:/series/one-piece"
    popular = asyncio.run(provider.popular())
    assert popular[0]["title"] == "Naruto"

    details = asyncio.run(provider.details("/series/one-piece"))
    assert details["title"] == "One Piece"
    assert details["genres"] == ["Action", "Adventure"]
    assert details["status"] == "ongoing"
    assert details["poster"] == "https://img.test/op.jpg"

    episodes = asyncio.run(provider.episodes("/series/one-piece"))
    assert [e["number"] for e in episodes] == [1.0, 2.0]
    assert episodes[0]["label"] == "S01E01"
    assert episodes[0]["url"] == "animegg:https://www.animegg.org/one-piece-episode-1"

    links = asyncio.run(provider.links("https://www.animegg.org/one-piece-episode-1"))
    assert [l["quality"] for l in links] == ["480p", "1080p"]
    assert links[0]["url"].startswith("https://www.animegg.org/play/550872/video.mp4")
    assert links[1]["url"] == "https://cdn.test/1080.mp4"
    assert links[0]["headers"]["Referer"] == "https://www.animegg.org/"


def test_animegg_fix_js_json_and_resolve_by_title():
    assert json.loads(fix_js_json('[{file: "/a.mp4", label: "720p"}]'))[0]["file"] == "/a.mp4"
    provider = AnimeGGProvider(http=animegg_http())
    links = asyncio.run(provider.resolve({"title": "One Piece", "season": 1, "episode": 1}))
    assert links and links[0]["quality"] == "480p"


# -------------------------------------------------------------------- Akwam

AKWAM_CARDS = """
<div class="col-lg-auto col-md-4 col-6 mb-12"><div class="entry-box">
  <div class="entry-image"><a href="https://akwam.ss/series/6045/one-of-a-kind-romance">
  <img data-src="https://img.test/ak.jpg"></a></div>
  <h3 class="entry-title"><a href="https://akwam.ss/series/6045/one-of-a-kind-romance">One of a Kind Romance</a></h3>
</div></div>
"""
AKWAM_DETAIL = """
<html><head><meta name="description" content="مسلسل مترجم"></head><body>
<h1 class="entry-title">One of a Kind Romance</h1>
<a href="/genre/romance">رومانسي</a>
<div id="series-episodes">
  <div class="col-6"><a href="https://akwam.ss/episode/107243/x/الحلقة-12"><h2>الحلقة 12</h2></a></div>
  <div class="col-6"><a href="https://akwam.ss/episode/107242/x/الحلقة-11"><h2>الحلقة 11</h2></a></div>
</div></body></html>
"""
AKWAM_MOVIE = '<html><body><h1 class="entry-title">A Movie</h1><a class="link-show" href="/watch/1/2/movie">مشاهدة</a></body></html>'
AKWAM_EPISODE = '<html><body><a class="link-show" href="https://akwam.ss/watch/186955/107141/x/%D8%A7%D9%84%D8%AD%D9%84%D9%82%D8%A9-1">مشاهدة</a></body></html>'
AKWAM_WATCH = '<html><body><video><source src="https://cdn.test/ep1.mp4" size="720"></video></body></html>'


def akwam_http():
    return FakeHttp(
        {
            "/search?q=one": (200, AKWAM_CARDS),
            "/movies": (200, AKWAM_CARDS),
            "/series/6045": (200, AKWAM_DETAIL),
            "/movie/99": (200, AKWAM_MOVIE),
            "/episode/107243": (200, AKWAM_EPISODE),
            "/episode/107242": (200, AKWAM_EPISODE),
            "/watch/186955": (200, AKWAM_WATCH),
            "/series": (200, AKWAM_CARDS),
        }
    )


def test_akwam_full_flow_and_arabic_seasons():
    provider = AkwamProvider(http=akwam_http())
    found = asyncio.run(provider.search("one"))
    assert found[0]["title"] == "One of a Kind Romance"
    assert found[0]["type"] == "series"
    assert found[0]["id"].startswith("akwam:https://akwam.ss/series/6045/")

    details = asyncio.run(provider.details("https://akwam.ss/series/6045/one-of-a-kind-romance"))
    assert details["title"] == "One of a Kind Romance"
    assert details["description"] == "مسلسل مترجم"

    episodes = asyncio.run(provider.episodes("https://akwam.ss/series/6045/one-of-a-kind-romance"))
    assert [e["number"] for e in episodes] == [11.0, 12.0]
    assert [e["label"] for e in episodes] == ["S01E11", "S01E12"]
    assert episodes[0]["url"].startswith("akwam:https://akwam.ss/episode/107242/")

    links = asyncio.run(provider.links("https://akwam.ss/episode/107242/x"))
    assert links[0]["url"] == "https://cdn.test/ep1.mp4"
    assert links[0]["quality"] == "720p"
    assert links[0]["server"] == "Akwam"
    assert links[0]["headers"]["Referer"] == "https://akwam.ss/episode/107242/x"
    # Arabic URLs in headers are percent-encoded before curl_cffi sends them (latin-1 headers).
    from app.providers.http import _header_safe

    assert "%D8" in _header_safe("https://akwam.ss/episode/107242/x/الحلقة-1")

    movie_episodes = asyncio.run(provider.episodes("https://akwam.ss/movie/99"))
    assert len(movie_episodes) == 1 and movie_episodes[0]["title"] == "فيلم"


AKWAM_CARD_TEMPLATE = """
<div class="col-lg-auto col-md-4 col-6 mb-12"><div class="entry-box">
  <div class="entry-image"><a href="https://akwam.ss/series/3911/the-last-of-us">
  <img data-src="https://img.test/lo.jpg"></a></div>
  <h3 class="entry-title"><a href="https://akwam.ss/series/3911/the-last-of-us">The Last of Us الموسم الاول</a></h3>
</div></div>
"""


def test_akwam_search_pages_until_title_match():
    """Old shows sit on later search pages; matched results come first."""
    http = FakeHttp(
        {
            "page=2": (200, AKWAM_CARD_TEMPLATE),
            "page=3": (200, AKWAM_CARDS),
            "search?q=": (200, AKWAM_CARDS + '<a href="https://akwam.ss/search?q=x&page=2">' + "</a>"),
        }
    )
    provider = AkwamProvider(http=http)
    found = asyncio.run(provider.search("The Last of Us", limit=5))
    assert found[0]["title"] == "The Last of Us الموسم الاول"
    assert any("page=2" in url for url, _ in http.calls)


# ------------------------------------------------------------------ registry

def test_registry_has_only_three_production_sources():
    providers = build_providers()
    assert list(providers.keys()) == list(PROVIDER_NAMES) == ["anikoto", "animegg", "akwam"]
    assert providers["anikoto"].base_url == "https://anikototv.bz"
    assert providers["animegg"].base_url == "https://www.animegg.org"
    assert providers["akwam"].base_url == "https://akwam.ss"


def test_provider_error_on_http_500():
    provider = AkwamProvider(http=FakeHttp({"/search": (500, "oops")}))
    with pytest.raises(ProviderError):
        asyncio.run(provider.search("one"))


@pytest.mark.skipif(
    __import__("os").environ.get("LIVE_TESTS") != "1",
    reason="live provider checks are opt-in: python scripts/provider_check.py",
)
def test_live_providers_opt_in():
    from scripts.provider_check import check_provider  # type: ignore

    providers = build_providers()
    for name, provider in providers.items():
        result = asyncio.run(check_provider(name, provider, "one"))
        assert result["passed"] >= 3, result


# ------------------------------------------------------- localised title match

from app.providers.base import BaseProvider


class _TitleProvider(BaseProvider):
    key = "fake"
    name = "Fake"
    base_url = "https://fake.test"

    def __init__(self, rows):
        super().__init__()
        self.rows = rows
        self.queries = []

    async def search(self, query, limit=20):
        self.queries.append(query)
        return list(self.rows)

    async def episodes(self, ref):
        return [self.episode_item("https://fake.test/movie/1", 1.0, title="فيلم", season=1)]

    async def links(self, episode_ref):
        return [{"url": "https://cdn.test/movie.mp4", "quality": "1080p", "type": "mp4", "server": "s1"}]


def test_resolve_accepts_localised_title_variant():
    rows = [
        {"id": "fake:series/1", "title": "Harry Potter", "type": "series", "url": "https://fake.test/series/1"},
        {"id": "fake:movie/1", "title": "Harry Potter and the Sorcerer's Stone", "type": "movie", "url": "https://fake.test/movie/1"},
    ]
    provider = _TitleProvider(rows)
    links = asyncio.run(
        provider.resolve({"title": "Harry Potter and the Philosopher's Stone", "type": "movie"})
    )
    assert links and links[0]["url"] == "https://cdn.test/movie.mp4"


def test_resolve_rejects_variant_with_different_number():
    rows = [
        {"id": "fake:movie/2", "title": "Harry Potter and the Deathly Hallows: Part 2", "type": "movie", "url": "https://fake.test/movie/2"},
    ]
    provider = _TitleProvider(rows)
    with pytest.raises(ProviderError):
        asyncio.run(
            provider.resolve({"title": "Harry Potter and the Deathly Hallows: Part 1", "type": "movie"})
        )
