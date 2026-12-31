"""News aggregation from keyless RSS feeds, translated to Arabic.

Thirty public feeds across anime, films and series, gaming, tech, world,
sports, business, science and health. Feeds are fetched concurrently and
cached in memory; titles are translated to Arabic through the shared
translation cache.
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
    {"id": "ann", "name": "Anime News Network", "url": "https://www.animenewsnetwork.com/newsfeed/rss.xml", "categories": ["anime"]},
    {"id": "animecorner", "name": "Anime Corner", "url": "https://animecorner.me/feed/", "categories": ["anime"]},
    {"id": "variety", "name": "Variety", "url": "https://variety.com/feed/", "categories": ["movies", "series"]},
    {"id": "deadline", "name": "Deadline", "url": "https://deadline.com/feed/", "categories": ["movies", "series"]},
    {"id": "thr", "name": "The Hollywood Reporter", "url": "https://www.hollywoodreporter.com/feed/", "categories": ["movies", "series"]},
    {"id": "screenrant", "name": "Screen Rant", "url": "https://screenrant.com/feed/", "categories": ["movies", "series"]},
    {"id": "collider", "name": "Collider", "url": "https://collider.com/feed/", "categories": ["movies", "series"]},
    {"id": "ign", "name": "IGN", "url": "https://feeds.ign.com/ign/all", "categories": ["gaming", "movies", "series"]},
    {"id": "gamespot", "name": "GameSpot", "url": "https://www.gamespot.com/feeds/mashup/", "categories": ["gaming"]},
    {"id": "polygon", "name": "Polygon", "url": "https://www.polygon.com/rss/index.xml", "categories": ["gaming"]},
    {"id": "eurogamer", "name": "Eurogamer", "url": "https://www.eurogamer.net/feed", "categories": ["gaming"]},
    {"id": "kotaku", "name": "Kotaku", "url": "https://kotaku.com/rss", "categories": ["gaming"]},
    {"id": "verge", "name": "The Verge", "url": "https://www.theverge.com/rss/index.xml", "categories": ["tech"]},
    {"id": "techcrunch", "name": "TechCrunch", "url": "https://techcrunch.com/feed/", "categories": ["tech", "business"]},
    {"id": "ars", "name": "Ars Technica", "url": "https://feeds.arstechnica.com/arstechnica/index", "categories": ["tech", "science"]},
    {"id": "engadget", "name": "Engadget", "url": "https://www.engadget.com/rss.xml", "categories": ["tech"]},
    {"id": "wired", "name": "Wired", "url": "https://www.wired.com/feed/rss", "categories": ["tech"]},
    {"id": "bbctech", "name": "BBC Technology", "url": "https://feeds.bbci.co.uk/news/technology/rss.xml", "categories": ["tech"]},
    {"id": "bbcworld", "name": "BBC World", "url": "https://feeds.bbci.co.uk/news/world/rss.xml", "categories": ["world"]},
    {"id": "aljazeera", "name": "Al Jazeera", "url": "https://www.aljazeera.com/xml/rss/all.xml", "categories": ["world"]},
    {"id": "skyworld", "name": "Sky News", "url": "https://feeds.skynews.com/feeds/rss/world.xml", "categories": ["world"]},
    {"id": "guardianworld", "name": "The Guardian", "url": "https://www.theguardian.com/world/rss", "categories": ["world"]},
    {"id": "bbcsport", "name": "BBC Sport", "url": "https://feeds.bbci.co.uk/sport/rss.xml", "categories": ["sports"]},
    {"id": "espn", "name": "ESPN", "url": "https://www.espn.com/espn/rss/news", "categories": ["sports"]},
    {"id": "cnbc", "name": "CNBC", "url": "https://www.cnbc.com/id/100003114/device/rss/rss.html", "categories": ["business"]},
    {"id": "bbcbiz", "name": "BBC Business", "url": "https://feeds.bbci.co.uk/news/business/rss.xml", "categories": ["business"]},
    {"id": "nasa", "name": "NASA", "url": "https://www.nasa.gov/rss/dyn/breaking_news.rss", "categories": ["science"]},
    {"id": "sciencedaily", "name": "ScienceDaily", "url": "https://www.sciencedaily.com/rss/all.xml", "categories": ["science"]},
    {"id": "bbcsci", "name": "BBC Science", "url": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml", "categories": ["science"]},
    {"id": "bbcnews_health", "name": "BBC Health", "url": "https://feeds.bbci.co.uk/news/health/rss.xml", "categories": ["health"]},
]

CATEGORIES: dict[str, str] = {
    "all": "كل الأخبار",
    "anime": "أنمي",
    "movies": "أفلام",
    "series": "مسلسلات",
    "gaming": "ألعاب",
    "tech": "تقنية",
    "world": "العالم",
    "sports": "رياضة",
    "business": "اقتصاد",
    "science": "علوم",
    "health": "صحة",
}

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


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
    # Atom links carry the URL in an attribute.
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
            if url and (medium == "image" or typ.startswith("image/") or tag in ("thumbnail",) or child.attrib.get("url", "").lower().endswith((".jpg", ".jpeg", ".png", ".webp"))):
                return url.strip()
    for child in node.iter():
        tag = child.tag.split("}", 1)[-1].lower()
        if tag == "enclosure":
            url = child.attrib.get("url") or ""
            if url and (child.attrib.get("type") or "").startswith("image/"):
                return url.strip()
    return None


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
        items.append(
            {
                "title": title,
                "title_ar": "",
                "link": link,
                "source": source["id"],
                "source_name": source["name"],
                "categories": list(source["categories"]),
                "category": source["categories"][0],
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

    async def get(
        self,
        category: str | None = None,
        limit: int = 40,
        refresh: bool = False,
        translate: bool = True,
    ) -> dict[str, Any]:
        cat = (category or "all").strip().lower()
        if cat not in CATEGORIES:
            cat = "all"
        everything = await self._load(refresh=refresh)
        if cat == "all":
            pool = everything
        else:
            pool = [i for i in everything if cat in i["categories"]]
        selected = [dict(i) for i in pool[:limit]]
        if translate and selected:
            try:
                translated = await self.translate_service.translate_batch(
                    [i["title"] for i in selected], target="ar", concurrency=8
                )
                for item, out in zip(selected, translated):
                    item["title_ar"] = out.get("translation") or ""
            except Exception:
                pass
        counts: dict[str, int] = {}
        for item in everything:
            for name in item["categories"]:
                counts[name] = counts.get(name, 0) + 1
        return {
            "category": cat,
            "categories": [
                {"id": key, "name": label, "count": (len(everything) if key == "all" else counts.get(key, 0))}
                for key, label in CATEGORIES.items()
            ],
            "sources": len(SOURCES),
            "total": len(pool),
            "count": len(selected),
            "updated_at": int(self._fetched_at),
            "items": selected,
        }
