"""Title metadata enrichment from free, keyless sources (AniList, Jikan, Kitsu).

Adds Arabic title/overview and a 0-100 score to search results and title pages.
All calls are best-effort: a failure never breaks the endpoint. Results are
cached in memory and in the local SQLite app_meta table.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any
from urllib.parse import quote

from .config import Settings
from .normalize import normalize_title

ANILIST_URL = "https://graphql.anilist.co"
JIKAN_URL = "https://api.jikan.moe/v4/anime"
KITSU_URL = "https://kitsu.io/api/edge/anime"
POLLINATIONS_URL = "https://text.pollinations.ai"

ANILIST_QUERY = """
query ($search: String, $genre: String) {
  Media(search: $search, genre: $genre, type: ANIME) {
    id
    title { romaji english native userPreferred }
    description(asHtml: false)
    meanScore
    averageScore
    genres
    seasonYear
    episodes
    format
  }
}
"""

ANILIST_GENRE_QUERY = """
query ($genre: String) {
  Page(perPage: 6) {
    media(genre: $genre, type: ANIME, sort: POPULARITY_DESC) {
      id
      title { romaji english native userPreferred }
      description(asHtml: false)
      meanScore averageScore genres seasonYear episodes format
    }
  }
}
"""

ANILIST_SHORT_QUERY = """
query {
  Page(perPage: 6) {
    media(type: ANIME, episodes_lesser: 27, episodes_greater: 3, format_in: [TV, TV_SHORT, ONA], sort: POPULARITY_DESC) {
      id
      title { romaji english native userPreferred }
      description(asHtml: false)
      meanScore averageScore genres seasonYear episodes format
    }
  }
}
"""

_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

TRANSLATE_SYSTEM = (
    "أنت مترجم عربي. أعد الترجمة العربية فقط دون أي شرح أو إضافات، واكتب كل الكلمات بحروف عربية فقط. "
    "لا تترجم أسماء الأعلام حرفياً بل استخدم الاسم العربي الشائع لها. "
    "لا تكشف أحداث القصة (بدون حرق) واختصر في جملتين."
)


def has_arabic(text: str | None) -> bool:
    return bool(text and _ARABIC_RE.search(text))


def clean_text(text: str | None, limit: int = 1200) -> str:
    raw = _HTML_TAG_RE.sub(" ", text or "")
    raw = raw.replace("&quot;", '"').replace("&amp;", "&").replace("&#039;", "'")
    return " ".join(raw.split())[:limit]


def _score(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    # Normalize every score to a 0-10 scale.
    if number > 10:
        number = number / 10.0
    if number > 10:
        number = 10.0
    return round(number, 1)


class MetadataService:
    """Best-effort metadata lookup with a translation step for Arabic fields."""

    def __init__(
        self,
        settings: Settings,
        db: Any | None = None,
        transport: Any | None = None,
        ttl: int = 7 * 24 * 3600,
    ):
        self.settings = settings
        self.db = db
        self._transport = transport
        self.ttl = ttl
        self._memory: dict[str, tuple[float, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ----------------------------------------------------------------- http

    async def _http_json(self, method: str, url: str, payload: dict[str, Any] | None = None, timeout: float = 6.0) -> Any:
        if self._transport is not None:
            return await self._transport(method, url, payload, timeout)

        def _send() -> Any:
            from curl_cffi import requests

            if method.upper() == "POST":
                response = requests.post(url, json=payload, timeout=timeout, impersonate="chrome")
            else:
                response = requests.get(url, timeout=timeout, impersonate="chrome")
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}")
            return response.json()

        return await asyncio.wait_for(asyncio.to_thread(_send), timeout=timeout + 1)

    async def _translate(self, title: str, overview: str) -> tuple[str, str]:
        """Translate title/overview to Arabic with the free Pollinations endpoint."""

        prompt = (
            "ترجم إلى العربية الفصحى المختصرة. أعد سطرين فقط بهذا الشكل:\n"
            "العنوان: <العنوان بالعربية>\n"
            "الملخص: <ملخص من جملتين بدون حرق>\n\n"
            f"العنوان: {title}\nالملخص: {overview[:900]}"
        )
        try:
            if self._transport is not None:
                raw = ""
            else:
                from .freeai import free_chat

                result = await free_chat(
                    [
                        {"role": "system", "content": TRANSLATE_SYSTEM},
                        {"role": "user", "content": prompt},
                    ],
                    proxy=self.settings.proxy,
                    timeout=9.0,
                    require_arabic=True,
                )
                raw = str(result["reply"]).strip()
        except Exception:
            return "", ""
        title_ar = ""
        overview_ar = ""
        for line in raw.splitlines():
            line = line.strip().strip("*").strip()
            if line.startswith("العنوان:"):
                title_ar = clean_text(line.split(":", 1)[1], 200)
            elif line.startswith("الملخص:"):
                overview_ar = clean_text(line.split(":", 1)[1], 900)
        if not overview_ar and raw and has_arabic(raw):
            overview_ar = clean_text(raw, 900)
        return title_ar, overview_ar

    # -------------------------------------------------------------- sources

    async def _anilist(self, title: str, genre: str | None = None, media_format: str | None = None) -> dict[str, Any] | None:
        variables: dict[str, Any] = {"search": title}
        if genre:
            variables["genre"] = genre
        data = await self._http_json("POST", ANILIST_URL, {"query": ANILIST_QUERY, "variables": variables})
        media = ((data or {}).get("data") or {}).get("Media")
        if not media or not isinstance(media, dict):
            return None
        names = media.get("title") or {}
        return {
            "source": "anilist",
            "title": names.get("english") or names.get("romaji") or names.get("userPreferred") or title,
            "title_ar": "",
            "overview": clean_text(media.get("description")),
            "overview_ar": "",
            "score": _score(media.get("meanScore") or media.get("averageScore")),
            "genres": list(media.get("genres") or []),
            "year": media.get("seasonYear"),
            "episodes": media.get("episodes"),
        }

    async def _jikan(self, title: str) -> dict[str, Any] | None:
        query = quote(title)
        data = await self._http_json("GET", f"{JIKAN_URL}?q={query}&limit=1")
        rows = (data or {}).get("data") or []
        if not rows:
            return None
        row = rows[0]
        title_ar = ""
        for entry in row.get("titles") or []:
            value = str(entry.get("title") or "")
            if has_arabic(value):
                title_ar = value
                break
        return {
            "source": "jikan",
            "title": row.get("title_english") or row.get("title") or title,
            "title_ar": title_ar,
            "overview": clean_text(row.get("synopsis")),
            "overview_ar": "",
            "score": _score(row.get("score")) if row.get("score") else None,
            "genres": [g.get("name") for g in row.get("genres") or [] if g.get("name")],
            "year": row.get("year"),
            "episodes": row.get("episodes"),
        }

    async def _kitsu(self, title: str) -> dict[str, Any] | None:
        query = quote(title)
        data = await self._http_json("GET", f"{KITSU_URL}?filter[text]={query}&page[limit]=1")
        rows = (data or {}).get("data") or []
        if not rows:
            return None
        attrs = rows[0].get("attributes") or {}
        titles = attrs.get("titles") or {}
        title_ar = ""
        for value in titles.values():
            if has_arabic(str(value)):
                title_ar = str(value)
                break
        return {
            "source": "kitsu",
            "title": titles.get("en") or attrs.get("canonicalTitle") or title,
            "title_ar": title_ar,
            "overview": clean_text(attrs.get("synopsis")),
            "overview_ar": "",
            "score": _score(attrs.get("averageRating")),
            "genres": [],
            "year": (attrs.get("startDate") or "")[:4] or None,
            "episodes": attrs.get("episodeCount"),
        }

    # -------------------------------------------------------------- lookup

    def _cache_get(self, key: str) -> dict[str, Any] | None:
        now = time.time()
        entry = self._memory.get(key)
        if entry and entry[0] > now:
            return entry[1]
        if self.db is not None:
            raw = self.db.get_meta("meta:v2:" + key)
            if raw:
                try:
                    stored = json.loads(raw)
                except ValueError:
                    stored = None
                if isinstance(stored, dict) and stored.get("expires_at", 0) > now:
                    payload = {k: v for k, v in stored.items() if k != "expires_at"}
                    self._memory[key] = (stored["expires_at"], payload)
                    return payload
        return None

    def _cache_put(self, key: str, payload: dict[str, Any]) -> None:
        expires = time.time() + self.ttl
        self._memory[key] = (expires, payload)
        if self.db is not None:
            stored = dict(payload)
            stored["expires_at"] = expires
            self.db.set_meta("meta:v2:" + key, json.dumps(stored, ensure_ascii=False))

    async def _lookup_base(self, key: str, title: str, genre: str | None, media_format: str | None) -> dict[str, Any] | None:
        for call in (
            lambda: self._anilist(title, genre=genre, media_format=media_format),
            lambda: self._jikan(title),
            lambda: self._kitsu(title),
        ):
            try:
                meta = await call()
            except Exception:
                meta = None
            if meta and (meta.get("overview") or meta.get("score") or meta.get("title")):
                return meta
        return None

    async def enrich(
        self,
        title: str | None,
        source_title: str = "",
        genre: str | None = None,
        media_format: str | None = None,
        translate: bool = True,
    ) -> dict[str, Any]:
        """Return title_ar, overview_ar, score (and raw metadata). Fresh copy per call."""
        raw_title = (source_title or title or "").strip()
        result: dict[str, Any] = {
            "title_ar": raw_title if has_arabic(raw_title) else "",
            "overview_ar": "",
            "overview": "",
            "score": None,
            "source": None,
            "title": raw_title,
        }
        lookup_title = title or source_title
        if not lookup_title and not genre:
            return result
        norm = normalize_title(lookup_title or f"{genre}:{media_format}")
        key = f"{norm}|{genre or ''}|{media_format or ''}"
        cached = self._cache_get(key)
        if cached is not None:
            merged = dict(result)
            merged.update(cached)
            return merged

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache_get(key)
            if cached is None:
                meta = await self._lookup_base(key, lookup_title or "", genre, media_format)
                if meta:
                    if not meta.get("title_ar") and has_arabic(raw_title):
                        meta["title_ar"] = raw_title
                    if translate and meta.get("overview") and not has_arabic(meta.get("overview")) and (
                        meta.get("title_ar") or True
                    ):
                        title_ar, overview_ar = await self._translate(
                            str(meta.get("title") or lookup_title), str(meta["overview"])
                        )
                        if title_ar and not meta.get("title_ar"):
                            meta["title_ar"] = title_ar
                        if overview_ar:
                            meta["overview_ar"] = overview_ar
                    # Cache complete results; cache partial ones (translation failed) briefly.
                    if meta.get("overview_ar") or not meta.get("overview") or not translate:
                        self._cache_put(key, meta)
                    else:
                        self._memory[key] = (time.time() + 300, meta)
                cached = meta or {}
            merged = dict(result)
            merged.update({k: v for k, v in cached.items() if v not in (None, "")})
            if not merged.get("title_ar") and has_arabic(raw_title):
                merged["title_ar"] = raw_title
            return merged

    async def suggestions(self, genre: str | None = None, media_format: str | None = None, limit: int = 3) -> list[dict[str, Any]]:
        """Real popular titles for the local assistant fallback."""
        if media_format == "TV_SHORT":
            payload: dict[str, Any] = {"query": ANILIST_SHORT_QUERY}
        else:
            payload = {"query": ANILIST_GENRE_QUERY, "variables": {"genre": genre or "Action"}}
        try:
            data = await self._http_json("POST", ANILIST_URL, payload)
            rows = (((data or {}).get("data") or {}).get("Page") or {}).get("media") or []
        except Exception:
            return []
        candidates: list[dict[str, Any]] = []
        for media in rows:
            names = media.get("title") or {}
            title = names.get("english") or names.get("romaji") or names.get("userPreferred") or ""
            if not title:
                continue
            if media_format == "TV_SHORT" and not (3 < int(media.get("episodes") or 0) < 27):
                continue
            overview = clean_text(media.get("description"))
            candidates.append(
                {
                    "title": title,
                    "title_ar": "",
                    "overview": overview,
                    "overview_ar": "",
                    "score": _score(media.get("meanScore") or media.get("averageScore")),
                    "episodes": media.get("episodes"),
                    "genres": media.get("genres") or [],
                    "source": "anilist",
                }
            )
            if len(candidates) >= limit:
                break
        if not candidates:
            return []

        async def _translate_item(item: dict[str, Any]) -> None:
            if not item.get("overview"):
                return
            try:
                title_ar, overview_ar = await asyncio.wait_for(
                    self._translate(item["title"], item["overview"]), timeout=10
                )
            except Exception:
                return
            if title_ar:
                item["title_ar"] = title_ar
            if overview_ar:
                item["overview_ar"] = overview_ar

        for item in candidates:
            await _translate_item(item)
        return candidates
