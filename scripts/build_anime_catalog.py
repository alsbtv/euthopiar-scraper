"""Build the large anime catalog inside the unified cache.

Sources:
* anime-offline-database (titles, years, episode counts, posters, scores, synonyms)
* AniList GraphQL (English/romaji titles, descriptions, genres, scores, covers)
* Anikoto and AnimeGG live scrapers (real works + real episode lists)

The script works on a local SQLite cache seeded from the committed snapshot and
never talks to Render. Run it locally, then commit app/data/cache_snapshot.json.gz.

Usage:
    python scripts/build_anime_catalog.py --data-dir /tmp/anime-build
    python scripts/build_anime_catalog.py --data-dir /tmp/anime-build --status
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.cache_snapshot import export_cache, load_cache
from app.catalog import (
    EXCLUDED_MEDIA_TYPES,
    UnifiedCatalog,
    dedupe_key,
    is_junk_title,
    normalize_media_type,
    work_id_for,
)
from app.config import Settings
from app.db import Database, now_iso
from app.fetch import Fetcher
from app.localize import has_arabic, translate_genres
from app.normalize import normalize_title
from app.providers.anikoto import AnikotoProvider
from app.providers.animegg import AnimeGGProvider
from app.snapshot import load_snapshot_into_db
from app.translate import TranslateService

AOD_URL = (
    "https://github.com/manami-project/anime-offline-database/releases/latest/download/"
    "anime-offline-database-minified.json"
)
ANILIST_URL = "https://graphql.anilist.co"
ANILIST_QUERY = """
query ($ids: [Int]) {
  Page(page: 1, perPage: 50) {
    media(id_in: $ids, type: ANIME) {
      id
      title { romaji english native }
      synonyms
      description(asHtml: false)
      meanScore
      genres
      seasonYear
      episodes
      format
      coverImage { large }
    }
  }
}
"""
ANILIST_TOP_QUERY = """
query ($page: Int) {
  Page(page: $page, perPage: 50) {
    media(type: ANIME, sort: POPULARITY_DESC) {
      id
      title { romaji english native }
      synonyms
      description(asHtml: false)
      meanScore
      genres
      seasonYear
      episodes
      format
      coverImage { large }
    }
  }
}
"""

_ADULT_TAGS = ("hentai", "porn", "explicit", "nsfw")
_TAG_GENRES = {
    "action": "Action",
    "adventure": "Adventure",
    "comedy": "Comedy",
    "drama": "Drama",
    "fantasy": "Fantasy",
    "horror": "Horror",
    "romance": "Romance",
    "sci fi": "Sci-Fi",
    "science fiction": "Sci-Fi",
    "slice of life": "Slice of Life",
    "sports": "Sports",
    "supernatural": "Supernatural",
    "thriller": "Thriller",
    "mystery": "Mystery",
    "music": "Music",
    "mecha": "Mecha",
    "psychological": "Psychological",
    "school": "School",
    "military": "Military",
    "historical": "Historical",
    "shounen": "Shounen",
    "seinen": "Seinen",
    "shoujo": "Shoujo",
    "isekai": "Isekai",
    "magic": "Magic",
    "martial arts": "Martial Arts",
    "demons": "Demons",
    "vampire": "Vampire",
}
_HTML_RE = re.compile(r"<[^>]+>")
_MAL_NOTE_RE = re.compile(r"\[Written by MAL Rewrite\]", re.IGNORECASE)
_SEASON_PATTERNS = (
    re.compile(r"\bseason\s*(\d{1,2})\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\s+season\b", re.IGNORECASE),
    re.compile(r"\bpart\s*(\d{1,2})\b", re.IGNORECASE),
)
_SLUG_SEASON_PATTERNS = (
    re.compile(r"-season-(\d{1,2})(?:-|$)", re.IGNORECASE),
    re.compile(r"-(\d{1,2})(?:st|nd|rd|th)-season(?:-|$)", re.IGNORECASE),
    re.compile(r"-part-(\d{1,2})(?:-|$)", re.IGNORECASE),
)


def season_from_title(title: str) -> int:
    for pattern in _SEASON_PATTERNS:
        match = pattern.search(title or "")
        if match:
            number = int(match.group(1))
            if 1 <= number <= 30:
                return number
    return 1


def season_from_slug(slug: str) -> int:
    for pattern in _SLUG_SEASON_PATTERNS:
        match = pattern.search(slug or "")
        if match:
            number = int(match.group(1))
            if 1 <= number <= 30:
                return number
    return 1


def clean_description(text: Any) -> str:
    raw = _HTML_RE.sub(" ", str(text or ""))
    raw = raw.replace("&quot;", '"').replace("&amp;", "&").replace("&#039;", "'").replace("&nbsp;", " ")
    raw = _MAL_NOTE_RE.sub("", raw)
    return " ".join(raw.split())[:1200]


def match_text(title: str) -> str:
    return dedupe_key(title or "", None, "anime").split("::", 1)[-1]


def load_aod(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        print("downloading anime-offline-database ->", path)
        path.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(AOD_URL, path)
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle).get("data") or []


def _anilist_post(query: str, variables: dict[str, Any], retries: int = 6) -> dict[str, Any]:
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    for attempt in range(retries):
        request = urllib.request.Request(
            ANILIST_URL,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "euthopiar-scraper/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                remaining = response.headers.get("X-RateLimit-Remaining")
                data = json.loads(response.read())
                if isinstance(data, dict) and data.get("errors"):
                    raise RuntimeError(str(data["errors"])[:200])
                if remaining is not None and int(remaining) <= 0:
                    time.sleep(62)
                return data
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504):
                wait = 30
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after:
                    try:
                        wait = max(5, int(float(retry_after)))
                    except ValueError:
                        pass
                print(f"anilist HTTP {exc.code}, waiting {wait}s")
                time.sleep(min(wait, 90))
                continue
            raise
        except Exception as exc:
            print(f"anilist error ({type(exc).__name__}: {str(exc)[:80]}), retry {attempt + 1}")
            time.sleep(5 * (attempt + 1))
    return {}


async def fetch_anilist(
    aod: list[dict[str, Any]], cache_path: Path, top_pages: int = 10, max_ids: int = 0
) -> dict[int, dict[str, Any]]:
    """Enrich anime with AniList data (cached on disk, resumable)."""
    cache: dict[str, dict[str, Any]] = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except ValueError:
            cache = {}
    ids: list[int] = []
    for entry in aod:
        for source in entry.get("sources") or []:
            match = re.search(r"anilist\.co/anime/(\d+)", str(source))
            if match:
                ids.append(int(match.group(1)))
                break
    # Include the most popular anime even if the offline database does not list them.
    for page in range(1, top_pages + 1):
        data = _anilist_post(ANILIST_TOP_QUERY, {"page": page})
        for media in (((data.get("data") or {}).get("Page") or {}).get("media") or []):
            key = str(media.get("id"))
            if key and key not in cache:
                cache[key] = media
            ids.append(int(media["id"]))
    ids = sorted(set(ids))
    if max_ids:
        ids = ids[:max_ids]
    pending = [anime_id for anime_id in ids if str(anime_id) not in cache]
    print(f"anilist: {len(ids)} ids, {len(pending)} pending, {len(cache)} cached")
    for start in range(0, len(pending), 50):
        chunk = pending[start : start + 50]
        data = _anilist_post(ANILIST_QUERY, {"ids": chunk})
        for media in (((data.get("data") or {}).get("Page") or {}).get("media") or []):
            cache[str(media.get("id"))] = media
        if (start // 50) % 10 == 0:
            cache_path.write_text(json.dumps(cache), encoding="utf-8")
            print(f"anilist progress {start + len(chunk)}/{len(pending)}")
        time.sleep(0.1)
    cache_path.write_text(json.dumps(cache), encoding="utf-8")
    return {int(key): value for key, value in cache.items()}


async def step_import_anime(
    catalog: UnifiedCatalog,
    aod: list[dict[str, Any]],
    anilist: dict[int, dict[str, Any]],
    alias_map: dict[str, str],
    anime_ids: dict[int, str],
) -> dict[str, int]:
    """Insert anime works from anime-offline-database + AniList."""
    db = catalog.db
    now = now_iso()
    rows: list[tuple[Any, ...]] = []
    sources: list[tuple[Any, ...]] = []
    episodes: list[tuple[Any, ...]] = []
    seen_keys: set[str] = set()
    skipped_adult = 0
    added = 0

    def add_entry(
        title: str,
        year: int | None,
        poster: str,
        description: str,
        genres: list[str],
        rating: float | None,
        anilist_id: str,
        total_episodes: int,
        synonyms: list[str],
        media: dict[str, Any] | None,
    ) -> str:
        nonlocal added
        title = " ".join((title or "").split())
        if not title or is_junk_title(title):
            return ""
        year = year if isinstance(year, int) and 1900 <= year <= 2100 else None
        key = dedupe_key(title, year, "anime")
        work_id = work_id_for(key)
        if work_id in seen_keys:
            return work_id
        seen_keys.add(work_id)
        season = season_from_title(title)
        genres_ar = translate_genres(genres)
        rows.append(
            (
                work_id, key, title, year, "anime", poster or "", description or "",
                json.dumps(genres, ensure_ascii=False), rating,
                json.dumps(genres_ar, ensure_ascii=False), "", "", anilist_id, now,
            )
        )
        if anilist_id:
            sources.append(
                (work_id, "anilist", "AniList", anilist_id, "anime",
                 f"https://anilist.co/anime/{anilist_id}", now)
            )
        if total_episodes and 0 < total_episodes <= 6000:
            for number in range(1, total_episodes + 1):
                episodes.append((work_id, season, float(number), f"Episode {number}", "", "anilist", now))
        added += 1
        # Alias map for merging live scraped works by title.
        aliases = [title] + list(synonyms or []) + list((media.get("synonyms") if media else []) or [])
        for alias in aliases:
            if not alias:
                continue
            mk = match_text(str(alias))
            if mk and mk not in alias_map:
                alias_map[mk] = work_id
        if anilist_id:
            anime_ids[int(anilist_id)] = work_id
        return work_id

    for entry in aod:
        title = str(entry.get("title") or "")
        tags = [str(tag).lower() for tag in (entry.get("tags") or [])]
        if any(any(bad in tag for bad in _ADULT_TAGS) for tag in tags):
            skipped_adult += 1
            continue
        if str(entry.get("type") or "").upper() == "UNKNOWN":
            continue
        anilist_id = ""
        for source in entry.get("sources") or []:
            match = re.search(r"anilist\.co/anime/(\d+)", str(source))
            if match:
                anilist_id = match.group(1)
                break
        media = anilist.get(int(anilist_id)) if anilist_id else None
        if media:
            names = media.get("title") or {}
            title = names.get("english") or names.get("romaji") or title
        genres: list[str] = []
        if media:
            genres = [str(g) for g in (media.get("genres") or [])]
            if any(g.lower() in ("hentai", "ecchi") for g in genres):
                skipped_adult += 1
                continue
        else:
            for tag in tags:
                mapped = _TAG_GENRES.get(tag)
                if mapped and mapped not in genres:
                    genres.append(mapped)
        year = entry.get("animeSeason") or {}
        season_year = year.get("year") if isinstance(year, dict) else None
        score = entry.get("score") or {}
        rating = None
        if media and media.get("meanScore"):
            rating = round(float(media["meanScore"]) / 10.0, 1)
        elif isinstance(score, dict) and score.get("arithmeticMean"):
            rating = round(float(score["arithmeticMean"]), 1)
        total = 0
        if media and media.get("episodes"):
            try:
                total = int(media["episodes"])
            except (TypeError, ValueError):
                total = 0
        if not total and entry.get("episodes"):
            try:
                total = int(entry["episodes"])
            except (TypeError, ValueError):
                total = 0
        synonyms = [str(s) for s in (entry.get("synonyms") or [])][:8]
        poster = ""
        if media and (media.get("coverImage") or {}).get("large"):
            poster = str(media["coverImage"]["large"])
        if not poster:
            poster = str(entry.get("picture") or entry.get("thumbnail") or "")
        description = clean_description(media.get("description")) if media else ""
        add_entry(
            title=title,
            year=season_year if isinstance(season_year, int) else None,
            poster=poster,
            description=description,
            genres=genres,
            rating=rating,
            anilist_id=anilist_id,
            total_episodes=total,
            synonyms=synonyms,
            media=media,
        )

    # Popular AniList entries missing from the offline database (recent anime).
    for anime_id, media in anilist.items():
        if anime_id in anime_ids:
            continue
        names = media.get("title") or {}
        genres = [str(g) for g in (media.get("genres") or [])]
        if any(g.lower() in ("hentai", "ecchi") for g in genres):
            continue
        total = 0
        try:
            total = int(media.get("episodes") or 0)
        except (TypeError, ValueError):
            total = 0
        add_entry(
            title=str(names.get("english") or names.get("romaji") or ""),
            year=media.get("seasonYear"),
            poster=str((media.get("coverImage") or {}).get("large") or ""),
            description=clean_description(media.get("description")),
            genres=genres,
            rating=round(float(media["meanScore"]) / 10.0, 1) if media.get("meanScore") else None,
            anilist_id=str(anime_id),
            total_episodes=total,
            synonyms=[str(s) for s in (media.get("synonyms") or [])][:8],
            media=media,
        )

    with db._lock:  # noqa: SLF001
        conn = db._conn
        conn.executemany(
            "INSERT INTO works (work_id, dedupe_key, title, year, media_type, poster, description, genres, rating, "
            "genres_ar, title_ar, overview_ar, anilist_id, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(work_id) DO UPDATE SET "
            "year = COALESCE(works.year, excluded.year), "
            "poster = CASE WHEN works.poster = '' THEN excluded.poster ELSE works.poster END, "
            "description = CASE WHEN works.description = '' THEN excluded.description ELSE works.description END, "
            "genres = CASE WHEN works.genres IN ('', '[]') THEN excluded.genres ELSE works.genres END, "
            "genres_ar = CASE WHEN works.genres_ar IN ('', '[]') THEN excluded.genres_ar ELSE works.genres_ar END, "
            "rating = COALESCE(works.rating, excluded.rating), "
            "anilist_id = CASE WHEN works.anilist_id = '' THEN excluded.anilist_id ELSE works.anilist_id END, "
            "updated_at = excluded.updated_at",
            rows,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO work_sources (work_id, addon_id, source_name, meta_id, meta_type, url, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            sources,
        )
        for start in range(0, len(episodes), 5000):
            conn.executemany(
                "INSERT OR IGNORE INTO episodes (work_id, season, episode, title, released, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                episodes[start : start + 5000],
            )
        conn.commit()
    print(f"anime works added: {added}, skipped adult: {skipped_adult}, episodes rows: {len(episodes)}")
    return {"works": added, "episodes": len(episodes), "skipped_adult": skipped_adult}


def _refresh_counts(catalog: UnifiedCatalog, work_ids: set[str]) -> None:
    if not work_ids:
        return
    with catalog.db._lock:  # noqa: SLF001
        conn = catalog.db._conn
        for work_id in work_ids:
            sources = conn.execute("SELECT COUNT(*) FROM work_sources WHERE work_id = ?", (work_id,)).fetchone()[0]
            episodes = conn.execute("SELECT COUNT(*) FROM episodes WHERE work_id = ?", (work_id,)).fetchone()[0]
            conn.execute(
                "UPDATE works SET sources_count = ?, episode_count = ? WHERE work_id = ?",
                (sources, episodes, work_id),
            )
        conn.commit()


async def _store_scraped_work(
    catalog: UnifiedCatalog,
    alias_map: dict[str, str],
    addon_id: str,
    source_name: str,
    meta_id: str,
    source_url: str,
    title: str,
    poster: str,
    description: str,
    genres: list[str],
    language: str,
    episodes: list[dict[str, Any]],
    season: int,
) -> str:
    db = catalog.db
    now = now_iso()
    mk = match_text(title)
    work_id = alias_map.get(mk)
    if not work_id:
        key = dedupe_key(title, None, "anime")
        work_id = work_id_for(key)
        alias_map[mk] = work_id
        genres_ar = translate_genres(genres)
        title_ar = title if has_arabic(title) else ""
        catalog._write(  # noqa: SLF001
            "INSERT INTO works (work_id, dedupe_key, title, year, media_type, poster, description, genres, rating, "
            "genres_ar, title_ar, overview_ar, anilist_id, updated_at) VALUES (?, ?, ?, NULL, 'anime', ?, ?, ?, NULL, ?, ?, '', '', ?) "
            "ON CONFLICT(work_id) DO UPDATE SET "
            "poster = CASE WHEN works.poster = '' THEN excluded.poster ELSE works.poster END, "
            "description = CASE WHEN works.description = '' THEN excluded.description ELSE works.description END, "
            "genres = CASE WHEN works.genres IN ('', '[]') THEN excluded.genres ELSE works.genres END, "
            "genres_ar = CASE WHEN works.genres_ar IN ('', '[]') THEN excluded.genres_ar ELSE works.genres_ar END, "
            "title_ar = CASE WHEN works.title_ar = '' THEN excluded.title_ar ELSE works.title_ar END",
            (
                work_id, key, title, poster, description[:1200],
                json.dumps(genres, ensure_ascii=False), json.dumps(genres_ar, ensure_ascii=False),
                title_ar, now,
            ),
        )
    else:
        catalog._write(  # noqa: SLF001
            "UPDATE works SET "
            "poster = CASE WHEN poster = '' THEN ? ELSE poster END, "
            "description = CASE WHEN description = '' THEN ? ELSE description END, "
            "genres = CASE WHEN genres IN ('', '[]') THEN ? ELSE genres END, "
            "genres_ar = CASE WHEN genres_ar IN ('', '[]') THEN ? ELSE genres_ar END "
            "WHERE work_id = ?",
            (
                poster, description[:1200], json.dumps(genres, ensure_ascii=False),
                json.dumps(translate_genres(genres), ensure_ascii=False), work_id,
            ),
        )
    catalog._write(  # noqa: SLF001
        "INSERT INTO work_sources (work_id, addon_id, source_name, meta_id, meta_type, url, updated_at) "
        "VALUES (?, ?, ?, ?, 'anime', ?, ?) "
        "ON CONFLICT(work_id, addon_id, meta_id) DO UPDATE SET source_name = excluded.source_name, updated_at = excluded.updated_at",
        (work_id, addon_id, source_name, meta_id, source_url, now),
    )
    # Replace metadata-only episodes for this season with the real scraped list.
    if episodes:
        catalog._write(  # noqa: SLF001
            "DELETE FROM episodes WHERE work_id = ? AND season = ? AND source = 'anilist'",
            (work_id, season),
        )
        rows = []
        for ep in episodes:
            number = ep.get("number")
            if number is None:
                continue
            try:
                number_f = float(number)
            except (TypeError, ValueError):
                continue
            ep_season = season
            rows.append(
                (
                    work_id, ep_season, number_f,
                    str(ep.get("title") or f"Episode {number_f:g}")[:300],
                    "", addon_id, now,
                )
            )
        if rows:
            with db._lock:  # noqa: SLF001
                db._conn.executemany(
                    "INSERT INTO episodes (work_id, season, episode, title, released, source, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(work_id, season, episode, source) DO UPDATE SET title = excluded.title, updated_at = excluded.updated_at",
                    rows,
                )
                db._conn.commit()
    _refresh_counts(catalog, {work_id})
    return work_id


async def scrape_anikoto(
    catalog: UnifiedCatalog,
    alias_map: dict[str, str],
    pages: int,
    cache_path: Path,
    concurrency: int = 6,
) -> dict[str, int]:
    provider = AnikotoProvider(timeout=20)
    if cache_path.exists():
        slugs: list[str] = json.loads(cache_path.read_text(encoding="utf-8"))
    else:
        slugs = []
        seen: set[str] = set()
        for page in range(1, pages + 1):
            try:
                text, _ = await provider._get(f"{provider.base_url}/most-viewed/?page={page}")
            except Exception as exc:
                print(f"anikoto listing page {page} failed: {type(exc).__name__}: {str(exc)[:80]}")
                continue
            for slug in re.findall(r"/watch/([a-z0-9-]+)(?:/ep-\d+)?", text):
                if slug not in seen:
                    seen.add(slug)
                    slugs.append(slug)
            if page % 25 == 0:
                print(f"anikoto listing page {page}/{pages}: {len(slugs)} slugs")
                cache_path.write_text(json.dumps(slugs), encoding="utf-8")
        cache_path.write_text(json.dumps(slugs), encoding="utf-8")
    print(f"anikoto slugs: {len(slugs)}")
    done = {
        row["meta_id"]
        for row in catalog._rows(  # noqa: SLF001
            "SELECT meta_id FROM work_sources WHERE addon_id = 'anikoto'"
        )
    }
    pending = [slug for slug in slugs if slug not in done]
    print(f"anikoto pending: {len(pending)}")
    semaphore = asyncio.Semaphore(concurrency)
    stats = {"ok": 0, "failed": 0, "episodes": 0}
    counter = 0

    async def _one(slug: str) -> None:
        nonlocal counter
        async with semaphore:
            ref = f"watch/{slug}"
            try:
                details, episodes = await asyncio.gather(
                    provider.details(ref), provider.episodes(ref)
                )
            except Exception:
                stats["failed"] += 1
                return
            title = str(details.get("title") or "").strip()
            if not title or is_junk_title(title):
                stats["failed"] += 1
                return
            season = season_from_slug(slug)
            stats["episodes"] += len(episodes)
            await _store_scraped_work(
                catalog,
                alias_map,
                "anikoto",
                "Anikoto",
                slug,
                f"{provider.base_url}/watch/{slug}",
                title,
                str(details.get("poster") or ""),
                str(details.get("description") or ""),
                [str(g) for g in (details.get("genres") or [])],
                "en",
                episodes,
                season,
            )
            stats["ok"] += 1
        counter += 1
        if counter % 100 == 0:
            print(f"anikoto progress {counter}/{len(pending)} ok={stats['ok']} failed={stats['failed']}")

    tasks = [asyncio.create_task(_one(slug)) for slug in pending]
    await asyncio.gather(*tasks, return_exceptions=True)
    print(f"anikoto done: {stats}")
    return stats


async def scrape_animegg(
    catalog: UnifiedCatalog,
    alias_map: dict[str, str],
    max_series: int,
    cache_path: Path,
    concurrency: int = 6,
) -> dict[str, int]:
    provider = AnimeGGProvider(timeout=20)
    if cache_path.exists():
        slugs: list[str] = json.loads(cache_path.read_text(encoding="utf-8"))
    else:
        slugs = []
        seen: set[str] = set()
        for ongoing in ("true", "false"):
            start = 0
            empty = 0
            while len(slugs) < max_series and empty < 3:
                url = (
                    f"{provider.base_url}/popular-series?sortBy=hits&sortDirection=DESC"
                    f"&ongoing={ongoing}&limit=50&start={start}"
                )
                try:
                    text, _ = await provider._get(url)
                except Exception as exc:
                    print(f"animegg listing failed at {start}: {type(exc).__name__}")
                    break
                found = re.findall(r"/series/([a-z0-9-]+)", text)
                new = 0
                for slug in found:
                    if slug.endswith("latest-episode") or slug in seen:
                        continue
                    seen.add(slug)
                    slugs.append(slug)
                    new += 1
                empty = empty + 1 if new == 0 else 0
                start += 50
                if len(slugs) >= max_series:
                    break
        cache_path.write_text(json.dumps(slugs), encoding="utf-8")
    slugs = slugs[:max_series]
    print(f"animegg slugs: {len(slugs)}")
    done = {
        row["meta_id"]
        for row in catalog._rows(  # noqa: SLF001
            "SELECT meta_id FROM work_sources WHERE addon_id = 'animegg'"
        )
    }
    pending = [slug for slug in slugs if slug not in done]
    print(f"animegg pending: {len(pending)}")
    semaphore = asyncio.Semaphore(concurrency)
    stats = {"ok": 0, "failed": 0, "episodes": 0}
    counter = 0

    async def _one(slug: str) -> None:
        nonlocal counter
        async with semaphore:
            ref = f"/series/{slug}"
            try:
                details, episodes = await asyncio.gather(
                    provider.details(ref), provider.episodes(ref)
                )
            except Exception:
                stats["failed"] += 1
                return
            title = str(details.get("title") or "").strip()
            if not title or is_junk_title(title):
                stats["failed"] += 1
                return
            season = season_from_slug(slug)
            stats["episodes"] += len(episodes)
            await _store_scraped_work(
                catalog,
                alias_map,
                "animegg",
                "AnimeGG",
                slug,
                f"{provider.base_url}/series/{slug}",
                title,
                str(details.get("poster") or ""),
                str(details.get("description") or ""),
                [str(g) for g in (details.get("genres") or [])],
                "en",
                episodes,
                season,
            )
            stats["ok"] += 1
        counter += 1
        if counter % 100 == 0:
            print(f"animegg progress {counter}/{len(pending)} ok={stats['ok']} failed={stats['failed']}")

    tasks = [asyncio.create_task(_one(slug)) for slug in pending]
    await asyncio.gather(*tasks, return_exceptions=True)
    print(f"animegg done: {stats}")
    return stats


async def pretranslate_top(catalog: UnifiedCatalog, settings: Settings, limit: int) -> int:
    """Pre-translate the works shown first on /bootstrap and /works pages."""
    service = TranslateService(settings, db=catalog.db)
    excluded = "(" + ", ".join(f"'{value}'" for value in EXCLUDED_MEDIA_TYPES) + ")"
    picks: list[dict[str, Any]] = []
    queries = (
        f"SELECT work_id, title, description FROM works WHERE media_type NOT IN {excluded} "
        "AND title_ar = '' ORDER BY episode_count DESC LIMIT ?",
        f"SELECT work_id, title, description FROM works WHERE media_type NOT IN {excluded} "
        "AND title_ar = '' ORDER BY sources_count DESC LIMIT ?",
        f"SELECT work_id, title, description FROM works WHERE media_type NOT IN {excluded} "
        "AND title_ar = '' ORDER BY updated_at DESC LIMIT ?",
        f"SELECT work_id, title, description FROM works WHERE media_type NOT IN {excluded} "
        "AND title_ar = '' ORDER BY rating DESC LIMIT ?",
    )
    seen: set[str] = set()
    per_query = max(1, limit // len(queries))
    for sql in queries:
        for row in catalog._rows(sql, (per_query,)):  # noqa: SLF001
            if row["work_id"] not in seen:
                seen.add(row["work_id"])
                picks.append(row)
    print(f"pretranslate works: {len(picks)}")
    semaphore = asyncio.Semaphore(5)
    done = 0

    async def _one(row: dict[str, Any]) -> None:
        nonlocal done
        async with semaphore:
            title = str(row.get("title") or "").strip()
            description = str(row.get("description") or "").strip()[:500]
            title_ar = ""
            overview_ar = ""
            if title:
                try:
                    result = await service.translate(title)
                    value = str(result.get("translation") or "").strip()
                    if value and has_arabic(value):
                        title_ar = value
                except Exception:
                    pass
            if description:
                try:
                    result = await service.translate(description)
                    value = str(result.get("translation") or "").strip()
                    if value and has_arabic(value):
                        overview_ar = value
                except Exception:
                    pass
            if title_ar or overview_ar:
                catalog.update_work_arabic(row["work_id"], title_ar, overview_ar)
        done += 1
        if done % 25 == 0:
            print(f"pretranslate {done}/{len(picks)}")

    await asyncio.gather(*(_one(row) for row in picks), return_exceptions=True)
    print(f"pretranslate done: {len(picks)}")
    return len(picks)


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=data_dir,
        sources_path=ROOT_DIR / "app" / "data" / "sources.json",
        snapshot_path=ROOT_DIR / "app" / "data" / "snapshot.json.gz",
        cache_snapshot_path=ROOT_DIR / "app" / "data" / "cache_snapshot.json.gz",
        cache_worker_enabled=False,
        translate_enabled=False,
    )
    db = Database(settings.db_path)
    if db.count_items() == 0:
        print("loading addon snapshot:", load_snapshot_into_db(db, settings.snapshot_path))
    fetcher = Fetcher(db, settings)
    catalog = UnifiedCatalog(db, fetcher, settings)
    if not catalog._scalar("SELECT COUNT(*) FROM works"):  # noqa: SLF001
        print("loading cache snapshot:", load_cache(catalog, settings.cache_snapshot_path))
    print("normalize media types:", catalog.normalize_media_types())
    print("backfill localization:", catalog.backfill_localization())

    # Alias map from existing anime works so scraped titles merge with them.
    alias_map: dict[str, str] = {}
    anime_ids: dict[int, str] = {}
    for row in catalog._rows(  # noqa: SLF001
        "SELECT work_id, title, dedupe_key, anilist_id FROM works WHERE media_type IN ('anime','tv','series')"
    ):
        mk = match_text(row["title"])
        alias_map.setdefault(mk, row["work_id"])
        if row.get("anilist_id"):
            try:
                anime_ids[int(row["anilist_id"])] = row["work_id"]
            except ValueError:
                pass

    if args.status:
        status = catalog.status()
        print(json.dumps(status, ensure_ascii=False, indent=1))
        await fetcher.close()
        db.close()
        return status

    if not args.skip_anime:
        aod = load_aod(Path(args.aod))
        print(f"anime-offline-database entries: {len(aod)}")
        anilist = await fetch_anilist(
            aod, Path(args.anilist_cache), top_pages=args.anilist_top_pages, max_ids=args.anilist_max_ids
        )
        print(f"anilist entries: {len(anilist)}")
        await step_import_anime(catalog, aod, anilist, alias_map, anime_ids)

    if args.anikoto_pages:
        await scrape_anikoto(
            catalog, alias_map, args.anikoto_pages, Path(args.anikoto_cache), concurrency=args.concurrency
        )
    if args.animegg_max:
        await scrape_animegg(
            catalog, alias_map, args.animegg_max, Path(args.animegg_cache), concurrency=args.concurrency
        )

    if args.pretranslate:
        await pretranslate_top(catalog, settings, args.pretranslate)

    print("normalize media types:", catalog.normalize_media_types())
    print("backfill localization:", catalog.backfill_localization())
    status = catalog.status()
    print("STATUS", json.dumps(status, ensure_ascii=False))
    if args.export:
        info = export_cache(catalog, args.out)
        print("EXPORT", json.dumps(info))
    await fetcher.close()
    db.close()
    return status


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="/tmp/anime-build")
    parser.add_argument("--aod", default="/tmp/anime-builder/aod.json")
    parser.add_argument("--anilist-cache", default="/tmp/anime-builder/anilist.json")
    parser.add_argument("--anilist-top-pages", type=int, default=10)
    parser.add_argument("--anilist-max-ids", type=int, default=0)
    parser.add_argument("--anikoto-cache", default="/tmp/anime-builder/anikoto_slugs.json")
    parser.add_argument("--animegg-cache", default="/tmp/anime-builder/animegg_slugs.json")
    parser.add_argument("--anikoto-pages", type=int, default=0)
    parser.add_argument("--animegg-max", type=int, default=0)
    parser.add_argument("--pretranslate", type=int, default=0)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--skip-anime", action="store_true")
    parser.add_argument("--export", action="store_true")
    parser.add_argument("--out", default=str(ROOT_DIR / "app" / "data" / "cache_snapshot.json.gz"))
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    status = asyncio.run(_run(args))
    print("FINAL", json.dumps(status, ensure_ascii=False))


if __name__ == "__main__":
    main()
