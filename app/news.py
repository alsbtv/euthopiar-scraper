"""News aggregation for anime, films and series only.

Public RSS feeds are fetched concurrently, sorted by date, classified by
type (anime / films / series), genre, and country for films and series.
Titles are translated to Arabic through the shared translation cache.
"""

from __future__ import annotations

import asyncio
import html
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

SOURCES: list[dict[str, Any]] = [
    {"id": "ann", "name": "Anime News Network", "url": "https://www.animenewsnetwork.com/newsfeed/rss.xml", "types": ["anime"]},
    {"id": "animecorner", "name": "Anime Corner", "url": "https://animecorner.me/feed/", "types": ["anime"]},
    {"id": "animeherald", "name": "Anime Herald", "url": "https://animeherald.com/feed/", "types": ["anime"]},
    {"id": "animesenpai", "name": "Anime Senpai", "url": "https://animesenpai.net/feed/", "types": ["anime"]},
    {"id": "animeuknews", "name": "Anime UK News", "url": "https://www.animeuknews.net/feed", "types": ["anime"]},
    {"id": "variety", "name": "Variety", "url": "https://variety.com/feed/", "types": ["movies", "series"]},
    {"id": "deadline", "name": "Deadline", "url": "https://deadline.com/feed/", "types": ["movies", "series"]},
    {"id": "thr", "name": "The Hollywood Reporter", "url": "https://www.hollywoodreporter.com/feed/", "types": ["movies", "series"]},
    {"id": "screenrant", "name": "Screen Rant", "url": "https://screenrant.com/feed/", "types": ["movies", "series"]},
    {"id": "collider", "name": "Collider", "url": "https://collider.com/feed/", "types": ["movies", "series"]},
    {"id": "movieweb", "name": "MovieWeb", "url": "https://movieweb.com/feed/", "types": ["movies", "series"]},
    {"id": "slashfilm", "name": "SlashFilm", "url": "https://www.slashfilm.com/feed/", "types": ["movies"]},
    {"id": "firstshowing", "name": "FirstShowing", "url": "https://www.firstshowing.net/feed/", "types": ["movies"]},
    {"id": "indiewire", "name": "IndieWire", "url": "https://www.indiewire.com/feed/", "types": ["movies", "series"]},
    {"id": "comicbook", "name": "ComicBook", "url": "https://comicbook.com/feed/", "types": ["movies", "series"]},
    {"id": "tvline", "name": "TVLine", "url": "https://www.tvline.com/feed/", "types": ["series"]},
    {"id": "soompi", "name": "Soompi", "url": "https://www.soompi.com/feed", "types": ["series"], "force_country": "korean"},
    {"id": "koreaboo", "name": "Koreaboo", "url": "https://www.koreaboo.com/feed/", "types": ["series"], "force_country": "korean"},
    {"id": "dramabeans", "name": "Dramabeans", "url": "https://www.dramabeans.com/feed/", "types": ["series"], "force_country": "korean"},
]

TYPE_NAMES: dict[str, str] = {"anime": "أنمي", "movies": "أفلام", "series": "مسلسلات"}

GENRE_NAMES: dict[str, str] = {
    "isekai": "إيسيكاي",
    "fantasy": "فانتازيا",
    "action": "أكشن",
    "adventure": "مغامرة",
    "romance": "رومانسي",
    "comedy": "كوميدي",
    "drama": "دراما",
    "horror": "رعب",
    "scifi": "خيال علمي",
    "slice_of_life": "حياة يومية",
    "sports": "رياضة",
    "mecha": "ميكا",
    "mystery": "غموض",
    "thriller": "إثارة",
    "supernatural": "خارق للطبيعة",
    "school": "مدرسي",
    "music": "موسيقى",
    "historical": "تاريخي",
    "crime": "جريمة",
    "animation": "رسوم متحركة",
    "family": "عائلي",
    "war": "حرب",
    "western": "غربي",
    "musical": "غنائي",
    "biography": "سيرة",
    "shonen": "شونين",
    "seinen": "سينين",
    "shojo": "شوجو",
    "idol": "آيدول",
    "villainess": "شريرة",
    "reincarnation": "تناسخ",
}

COUNTRY_NAMES: dict[str, str] = {
    "korean": "كوري",
    "japanese": "ياباني",
    "chinese": "صيني",
    "turkish": "تركي",
    "thai": "تايلندي",
    "arabic": "عربي",
    "indian": "هندي",
    "latin": "لاتيني",
    "western": "أمريكي وأوروبي",
}

ANIME_ONLY_GENRES = {"isekai", "mecha", "slice_of_life", "shonen", "seinen", "shojo", "idol", "villainess", "reincarnation"}
NOT_FOR_ANIME = {"crime", "biography", "western", "family", "musical"}

GENRE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "isekai": ("isekai", "reincarnated in another world", "transported to another world", "summoned to another world", "another world"),
    "fantasy": ("fantasy", "magic", "magical", "dragon", "wizard", "witch", "sorcer", "kingdom", "demon lord", "fairy"),
    "action": ("action", "fight", "battle", "combat", "warrior", "superhero"),
    "adventure": ("adventure", "journey", "quest", "pirate", "treasure", "expedition"),
    "romance": ("romance", "romantic", "love story", "dating", "crush", "falls in love", "rom-com", "romcom", "wedding", "marriage"),
    "comedy": ("comedy", "comedic", "sitcom", "funny", "parody", "laugh"),
    "drama": ("drama", "emotional", "tearjerker", "family saga"),
    "horror": ("horror", "scary", "haunted", "ghost", "zombie", "slasher", "possession", "terrifying"),
    "scifi": ("sci-fi", "science fiction", "sci fi", "space", "alien", "futuristic", "cyberpunk", "time travel", "robot", "android", "dystopian", "apocalypse"),
    "slice_of_life": ("slice of life", "slice-of-life", "everyday life", "daily life", "cooking", "bakery"),
    "sports": ("sports", "football", "soccer", "basketball", "baseball", "volleyball", "tennis", "boxer", "boxing", "athlete", "olympic"),
    "mecha": ("mecha", "gundam", "giant robot", "mech pilot"),
    "mystery": ("mystery", "detective", "whodunit", "investigation", "murder case", "clue"),
    "thriller": ("thriller", "suspense", "serial killer", "kidnap", "chase"),
    "supernatural": ("supernatural", "vampire", "werewolf", "demon", "spirit", "yokai", "curse", "exorcis", "goddess"),
    "school": ("school", "high school", "classroom", "student council", "academy", "university", "college"),
    "music": ("music", "band", "singer", "idol", "concert", "song", "musical"),
    "historical": ("historical", "samurai", "edo period", "medieval", "victorian", "world war", "ancient", "period drama", "joseon", "sengoku"),
    "crime": ("crime", "heist", "mafia", "gangster", "cartel", "cop", "police", "drug lord", "assassin"),
    "animation": ("animated", "animation", "pixar", "disney animation", "stop-motion"),
    "family": ("family", "kids", "children"),
    "war": ("war", "soldier", "battlefield", "army", "military"),
    "western": ("western", "cowboy", "outlaw", "frontier"),
    "biography": ("biopic", "biography", "true story", "based on the life"),
    "musical": ("broadway",),
    "shonen": ("shonen", "shounen"),
    "seinen": ("seinen",),
    "shojo": ("shojo", "shoujo"),
    "idol": ("idol", "vtuber"),
    "villainess": ("villainess", "otome game", "otome"),
    "reincarnation": ("reincarnated", "reincarnation", "reborn", "second life"),
}

COUNTRY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "korean": ("k-drama", "kdrama", "k drama", "korean", "korea", "seoul", "hangul", "hallyu"),
    "japanese": ("j-drama", "jdrama", "japanese", "japan", "tokyo", "kyoto", "live-action", "j-pop", "shogun"),
    "chinese": ("c-drama", "cdrama", "chinese", "china", "mandarin", "beijing", "xianxia", "wuxia", "shanghai", "douban"),
    "turkish": ("turkish", "türkiye", "turkiye", "turkey", "istanbul", "dizi", "ottoman"),
    "thai": ("thai", "thailand", "bangkok", "lakorn", "bl series"),
    "arabic": ("arabic", "egyptian", "egypt", "ramadan", "khaleeji", "gulf", "saudi", "lebanese", "moroccan", "syrian drama"),
    "indian": ("bollywood", "indian", "hindi", "mumbai", "tollywood", "kollywood"),
    "latin": ("telenovela", "mexican", "mexico", "spanish-language", "colombian", "brazilian", "argentine", "latin american"),
}

# Word-start patterns so short words like "war" do not match "awards".
_GENRE_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    genre: tuple(re.compile(r"\b" + re.escape(word) + r"\w*") for word in words)
    for genre, words in GENRE_KEYWORDS.items()
}

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


# Word-start patterns so short words like "war" do not match "awards".
_GENRE_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    genre: tuple(re.compile(r"\b" + re.escape(word) + r"\w*") for word in words)
    for genre, words in GENRE_KEYWORDS.items()
}


def _clean(text: str | None) -> str:
    if not text:
        return ""
    value = _TAG_RE.sub(" ", html.unescape(str(text)))
    return _SPACE_RE.sub(" ", value).strip()


def _parse_date(value: str | None) -> float:
    if not value:
        return 0.0
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.timestamp()
    except ValueError:
        pass
    for fmt in (
        "%a, %d %b %Y %H:%M:%S %z",
        "%a, %d %b %Y %H:%M:%S %Z",
        "%a, %d %b %Y %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%SZ",
    ):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return 0.0


def _children(node: ET.Element, names: tuple[str, ...]) -> ET.Element | None:
    for child in node:
        tag = child.tag.split("}", 1)[-1].lower()
        if tag in names:
            return child
    return None


def _text(node: ET.Element, names: tuple[str, ...]) -> str:
    child = _children(node, names)
    if child is None:
        return ""
    if child.text:
        return _clean(child.text)
    return ""


def _link(node: ET.Element) -> str:
    for child in node:
        tag = child.tag.split("}", 1)[-1].lower()
        if tag == "link":
            href = child.attrib.get("href")
            if href:
                return href.strip()
            if child.text:
                return child.text.strip()
    guid = _children(node, ("guid", "id"))
    if guid is not None and guid.text and guid.text.strip().startswith("http"):
        return guid.text.strip()
    return ""


def _image(node: ET.Element) -> str | None:
    for child in node:
        tag = child.tag.split("}", 1)[-1].lower()
        if tag in ("content", "thumbnail", "enclosure"):
            url = child.attrib.get("url") or child.attrib.get("href")
            medium = (child.attrib.get("medium") or "").lower()
            typ = (child.attrib.get("type") or "").lower()
            if url and (
                medium == "image"
                or typ.startswith("image/")
                or tag == "thumbnail"
                or url.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
            ):
                return url.strip()
    for child in node.iter():
        tag = child.tag.split("}", 1)[-1].lower()
        if tag == "enclosure":
            url = child.attrib.get("url") or ""
            if url and (child.attrib.get("type") or "").startswith("image/"):
                return url.strip()
    return None


_SERIES_HINTS = (
    "series", "season", "episode", "tv show", "tv series", "limited series",
    "renewed", "cancelled", "canceled", "premiere date", "episodes", "showrunner",
    "midseason", "finale", "k-drama", "kdrama", "c-drama", "j-drama", "telenovela",
)


def _detect_type(source: dict[str, Any], text: str) -> str | None:
    types = source["types"]
    if len(types) == 1:
        return types[0]
    if "series" in types and any(hint in text for hint in _SERIES_HINTS):
        return "series"
    if "movies" in types:
        return "movies"
    return types[0]


def classify(text: str, news_type: str, source: dict[str, Any]) -> tuple[list[str], str | None]:
    lowered = text.lower()
    genres = [g for g, patterns in _GENRE_PATTERNS.items() if any(p.search(lowered) for p in patterns)]
    if news_type == "anime":
        genres = [g for g in genres if g not in NOT_FOR_ANIME]
    else:
        genres = [g for g in genres if g not in ANIME_ONLY_GENRES]
    country: str | None = source.get("force_country")
    if country is None and news_type in ("movies", "series"):
        for code, words in COUNTRY_KEYWORDS.items():
            if any(w in lowered for w in words):
                country = code
                break
        if country is None:
            country = "western"
    return genres, country


def parse_feed(content: bytes, source: dict[str, Any], per_feed: int = 12) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return []
    nodes = root.findall(".//item")
    if not nodes:
        nodes = [n for n in root.iter() if n.tag.split("}", 1)[-1].lower() == "entry"]
    items: list[dict[str, Any]] = []
    for node in nodes[:per_feed]:
        title = _text(node, ("title",))
        link = _link(node)
        if not title or not link:
            continue
        summary = _text(node, ("description", "summary", "content", "encoded"))
        published = _text(node, ("pubdate", "published", "updated", "date"))
        text = f"{title} {summary}"
        news_type = _detect_type(source, text.lower())
        if news_type is None:
            continue
        genres, country = classify(text, news_type, source)
        items.append(
            {
                "title": title,
                "title_ar": "",
                "link": link,
                "source": source["id"],
                "source_name": source["name"],
                "type": news_type,
                "type_name": TYPE_NAMES[news_type],
                "genres": genres,
                "country": country,
                "country_name": COUNTRY_NAMES.get(country) if country else None,
                "published": _parse_date(published),
                "summary": summary[:320],
                "image": _image(node),
            }
        )
    return items


class NewsService:
    def __init__(self, translate_service: Any, ttl: float = 600.0):
        self.translate_service = translate_service
        self.ttl = ttl
        self._items: list[dict[str, Any]] = []
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    def _fetch_sync(self, url: str) -> bytes:
        from curl_cffi import requests

        response = requests.get(url, impersonate="chrome", timeout=12)
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}")
        return response.content

    async def _fetch_one(self, source: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            content = await asyncio.wait_for(asyncio.to_thread(self._fetch_sync, source["url"]), timeout=15)
        except Exception:
            return []
        return parse_feed(content, source)

    async def _load(self, refresh: bool = False) -> list[dict[str, Any]]:
        now = time.time()
        if not refresh and self._items and now - self._fetched_at < self.ttl:
            return self._items
        async with self._lock:
            now = time.time()
            if not refresh and self._items and now - self._fetched_at < self.ttl:
                return self._items
            chunks = await asyncio.gather(*(self._fetch_one(s) for s in SOURCES))
            seen: set[str] = set()
            merged: list[dict[str, Any]] = []
            for chunk in chunks:
                for item in chunk:
                    link = item["link"].split("#", 1)[0]
                    if link in seen:
                        continue
                    seen.add(link)
                    merged.append(item)
            merged.sort(key=lambda i: i["published"], reverse=True)
            if merged:
                self._items = merged
                self._fetched_at = now
            return self._items

    def _filters(self, everything: list[dict[str, Any]]) -> dict[str, Any]:
        types: dict[str, int] = {}
        genres: dict[str, dict[str, int]] = {t: {} for t in TYPE_NAMES}
        countries: dict[str, dict[str, int]] = {t: {} for t in ("movies", "series")}
        for item in everything:
            t = item["type"]
            types[t] = types.get(t, 0) + 1
            for g in item["genres"]:
                genres[t][g] = genres[t].get(g, 0) + 1
            if t in countries and item.get("country"):
                countries[t][item["country"]] = countries[t].get(item["country"], 0) + 1

        def as_list(counter: dict[str, int], names: dict[str, str], exclude: set[str] = set()) -> list[dict[str, Any]]:
            entries = [
                {"id": key, "name": names[key], "count": count}
                for key, count in counter.items()
                if key in names and key not in exclude
            ]
            entries.sort(key=lambda e: e["count"], reverse=True)
            return entries

        return {
            "types": [
                {"id": "all", "name": "كل الأخبار", "count": len(everything)},
                *[
                    {"id": t, "name": TYPE_NAMES[t], "count": types.get(t, 0)}
                    for t in ("anime", "movies", "series")
                ],
            ],
            "anime": {"genres": as_list(genres["anime"], GENRE_NAMES)},
            "movies": {
                "genres": as_list(genres["movies"], GENRE_NAMES, ANIME_ONLY_GENRES),
                "countries": as_list(countries["movies"], COUNTRY_NAMES),
            },
            "series": {
                "genres": as_list(genres["series"], GENRE_NAMES, ANIME_ONLY_GENRES),
                "countries": as_list(countries["series"], COUNTRY_NAMES),
            },
        }

    async def get(
        self,
        news_type: str | None = None,
        genre: str | None = None,
        country: str | None = None,
        limit: int = 40,
        refresh: bool = False,
        translate: bool = True,
    ) -> dict[str, Any]:
        typ = (news_type or "all").strip().lower()
        if typ not in ("all", "anime", "movies", "series"):
            typ = "all"
        gen = (genre or "").strip().lower() or None
        if gen and gen not in GENRE_NAMES:
            gen = None
        ctry = (country or "").strip().lower() or None
        if ctry and ctry not in COUNTRY_NAMES:
            ctry = None
        everything = await self._load(refresh=refresh)
        pool = everything
        if typ != "all":
            pool = [i for i in pool if i["type"] == typ]
        if gen:
            pool = [i for i in pool if gen in i["genres"]]
        if ctry:
            pool = [i for i in pool if i.get("country") == ctry]
        selected = [dict(i) for i in pool[:limit]]
        for item in selected:
            item["genre_names"] = [GENRE_NAMES[g] for g in item["genres"] if g in GENRE_NAMES]
        if translate and selected:
            try:
                translated = await self.translate_service.translate_batch(
                    [i["title"] for i in selected], target="ar", concurrency=8
                )
                for item, out in zip(selected, translated):
                    item["title_ar"] = out.get("translation") or ""
            except Exception:
                pass
        return {
            "type": typ,
            "genre": gen,
            "country": ctry,
            "sources": len(SOURCES),
            "total": len(pool),
            "count": len(selected),
            "updated_at": int(self._fetched_at),
            "filters": self._filters(everything),
            "items": selected,
        }
