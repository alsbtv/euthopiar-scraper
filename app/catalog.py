"""Unified catalog cache built from every indexed addon.

The index (``items``) lists 1500+ addons: Stremio/Nuvio manifests, JS plugin repos,
Aniyomi extensions and extractors. This module turns that index into real content:

* ``cache_tasks`` is a resumable queue of catalog/meta URLs.
* ``works`` holds one row per unique title after de-duplication.
* ``work_sources`` links each work to the addons that expose it.
* ``episodes`` holds unique season/episode rows per work.

The queue starts as soon as the app asks for content (``/bootstrap`` or ``/home``)
and keeps running in the background. Every task is bounded, retried a few times and
stores its own failure reason, so a single dead addon can never stall the queue.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Iterable
from urllib.parse import quote, unquote

from .config import Settings
from .db import Database, now_iso
from .fetch import Fetcher
from .localize import has_arabic, translate_genres, translate_genres_en
from .normalize import clean_display_title, normalize_title

# Types that never appear in the cache responses (/bootstrap, /works, /search).
# Rows stay in the database so the filter can be lifted later.
EXCLUDED_MEDIA_TYPES = (
    "sports",
    "sport",
    "channel",
    "live",
    "jav",
    "porn",
    "audiobook",
    "radio",
    "other",
)
_EXCLUDED_SQL = "(" + ", ".join(f"'{value}'" for value in EXCLUDED_MEDIA_TYPES) + ")"
_TYPE_EXPR = "CASE WHEN media_type IN ('tv', 'series') THEN 'series' ELSE media_type END"


def normalize_media_type(media_type: str | None) -> str:
    value = (media_type or "").strip().lower()
    if value == "tv":
        return "series"
    return value

SCHEMA = """
CREATE TABLE IF NOT EXISTS cache_tasks (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    url TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    addon_id TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT '',
    meta_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    items_seen INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cache_tasks_url ON cache_tasks(url);
CREATE INDEX IF NOT EXISTS idx_cache_tasks_status ON cache_tasks(status);

CREATE TABLE IF NOT EXISTS works (
    work_id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL,
    title TEXT NOT NULL,
    year INTEGER,
    media_type TEXT NOT NULL DEFAULT '',
    poster TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    genres TEXT NOT NULL DEFAULT '[]',
    rating REAL,
    popularity REAL NOT NULL DEFAULT 0,
    genres_en TEXT NOT NULL DEFAULT '[]',
    episode_count INTEGER NOT NULL DEFAULT 0,
    sources_count INTEGER NOT NULL DEFAULT 0,
    imdb_id TEXT NOT NULL DEFAULT '',
    tmdb_id TEXT NOT NULL DEFAULT '',
    anilist_id TEXT NOT NULL DEFAULT '',
    title_ar TEXT NOT NULL DEFAULT '',
    overview_ar TEXT NOT NULL DEFAULT '',
    genres_ar TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_works_key ON works(dedupe_key, media_type);
CREATE INDEX IF NOT EXISTS idx_works_updated ON works(updated_at);
CREATE INDEX IF NOT EXISTS idx_works_title ON works(title COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS work_sources (
    work_id TEXT NOT NULL,
    addon_id TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    meta_id TEXT NOT NULL,
    meta_type TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (work_id, addon_id, meta_id)
);
CREATE INDEX IF NOT EXISTS idx_work_sources_work ON work_sources(work_id);

CREATE TABLE IF NOT EXISTS episodes (
    work_id TEXT NOT NULL,
    season INTEGER NOT NULL DEFAULT 0,
    episode REAL NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    released TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (work_id, season, episode, source)
);
CREATE INDEX IF NOT EXISTS idx_episodes_work ON episodes(work_id);
"""

_SEASON_WORDS = re.compile(
    r"\b(?:season|series|part|cour)\s*\d{1,2}\b|\b(?:s|saison)\d{1,2}\b", re.IGNORECASE
)
_DECADE = re.compile(r"\b(19|20)\d{2}\b")
_BAD_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
_PUNCT = re.compile(r"[^\w\u0600-\u06FF]+")
_JUNK_TITLES = {"loading...", "loading", "loading…", "n/a", "na", "none", "null", "test", "undefined"}
_JUNK_FRAGMENTS = ("рейтинг", "kinopoisk", "rating:", "vote average")


def is_junk_title(title: str) -> bool:
    """Reject placeholder titles some addons return instead of real works."""
    text = (title or "").strip()
    if len(text) < 2:
        return True
    lower = text.lower()
    if lower in _JUNK_TITLES:
        return True
    if any(fragment in lower for fragment in _JUNK_FRAGMENTS):
        return True
    # Some addons use a formatted "2026 · Venice · In competition" row as a title.
    if text.count("·") >= 1:
        return True
    if re.fullmatch(r"[\d\s.:/-]+", text):
        return True
    return False


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_year(*values: Any) -> int | None:
    """Return the first plausible release year found in the given values."""
    for value in values:
        if isinstance(value, int) and 1900 <= value <= 2100:
            return value
        if not isinstance(value, str):
            continue
        for match in _BAD_YEAR.finditer(value):
            year = int(match.group(1))
            if 1900 <= year <= 2100:
                return year
    return None


def dedupe_key(title: str, year: int | None = None, media_type: str = "") -> str:
    """Stable key that merges the same title across addons.

    The title is folded (lowercase, punctuation removed, season words dropped) and
    combined with the media type. The year is kept only as a secondary signal: two
    addons often disagree about the year of the same show, so the key itself stays
    year-free and the year is stored on the row.
    """
    text = normalize_title(title or "")
    text = _SEASON_WORDS.sub(" ", text)
    text = _PUNCT.sub(" ", text)
    text = " ".join(text.split())
    if not text:
        text = _digest((title or "").strip())[:16]
    media = (media_type or "").strip().lower()
    return f"{media}::{text}"


def work_id_for(key: str) -> str:
    return "wrk_" + _digest(key)[:20]


# Extra option keys a Stremio catalog can slice by (TMDB, Nuvio, Cinemeta, ...).
_FILTER_KEYS = ("genre", "year", "language")


def catalog_url(
    base: str,
    media_type: str,
    catalog_id: str,
    skip: int = 0,
    genre: str | None = None,
    year: str | None = None,
    language: str | None = None,
) -> str:
    base = base.rstrip("/")
    extra: list[str] = []
    for key, value in (("genre", genre), ("year", year), ("language", language)):
        if value:
            extra.append(f"{key}=" + quote(str(value), safe=""))
    if skip:
        extra.append(f"skip={int(skip)}")
    if extra:
        return f"{base}/catalog/{media_type}/{catalog_id}/{'&'.join(extra)}.json"
    return f"{base}/catalog/{media_type}/{catalog_id}.json"


_CATALOG_PATH_RE = re.compile(r"^(.*)/catalog/([^/]+)/([^/?]+?)(?:/([^/?]+))?\.json$")


def parse_catalog_url(url: str) -> tuple[str, str, str, int, str | None, dict[str, str]] | None:
    """Split a catalog URL into (base, media_type, catalog_id, skip, genre, options)."""
    match = _CATALOG_PATH_RE.match(url or "")
    if not match:
        return None
    base, media_type, catalog_id, extra = match.group(1), match.group(2), match.group(3), match.group(4) or ""
    skip = 0
    genre: str | None = None
    options: dict[str, str] = {}
    for part in extra.split("&"):
        key, _, value = part.partition("=")
        if key == "skip" and value.isdigit():
            skip = int(value)
        elif key in _FILTER_KEYS and value:
            decoded = unquote(value)
            options[key] = decoded
            if key == "genre":
                genre = decoded
    return base, media_type, catalog_id, skip, genre, options


# Catalog ids/names with these words are adult or channel feeds and never cached.
_SKIP_CATALOG_WORDS = (
    "porn",
    "hentai",
    "xxx",
    "adult",
    "nsfw",
    "erotic",
    "onlyfans",
    "brazzers",
    "rule34",
    "jable",
    "javhd",
)


def _skip_catalog(catalog_id: str, name: str) -> bool:
    text = f"{catalog_id} {name}".lower()
    return any(word in text for word in _SKIP_CATALOG_WORDS)


def meta_url(base: str, media_type: str, meta_id: str) -> str:
    return f"{base.rstrip('/')}/meta/{media_type}/{meta_id}.json"


def manifest_base(repo_url: str) -> str:
    url = (repo_url or "").strip()
    for suffix in ("/manifest.json", "manifest.json"):
        if url.endswith(suffix):
            return url[: -len(suffix)].rstrip("/")
    return url.rstrip("/")


def _json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw:
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return []
        return value if isinstance(value, list) else []
    return []


class UnifiedCatalog:
    """Builds and serves one de-duplicated catalog from every indexed addon."""

    def __init__(self, db: Database, fetcher: Fetcher, settings: Settings):
        self.db = db
        self.fetcher = fetcher
        self.settings = settings
        self._task: asyncio.Task[Any] | None = None
        self._stop = False
        self._autosaving = False
        self.ensure_schema()

    # --------------------------------------------------------------- storage
    def ensure_schema(self) -> None:
        with self.db._lock:  # noqa: SLF001 - shared connection by design
            self.db._conn.executescript(SCHEMA)
            existing = {
                row[1]
                for row in self.db._conn.execute("PRAGMA table_info(works)").fetchall()
            }
            for column, ddl in (
                ("title_ar", "TEXT NOT NULL DEFAULT ''"),
                ("overview_ar", "TEXT NOT NULL DEFAULT ''"),
                ("genres_ar", "TEXT NOT NULL DEFAULT '[]'"),
                ("popularity", "REAL NOT NULL DEFAULT 0"),
                ("genres_en", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if column not in existing:
                    self.db._conn.execute(f"ALTER TABLE works ADD COLUMN {column} {ddl}")
            self.db._conn.commit()

    def _rows(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.db._lock:  # noqa: SLF001
            rows = self.db._conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def _scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        with self.db._lock:  # noqa: SLF001
            row = self.db._conn.execute(sql, tuple(params)).fetchone()
        return row[0] if row else None

    def _write(self, sql: str, params: Iterable[Any] = ()) -> None:
        with self.db._lock:  # noqa: SLF001
            self.db._conn.execute(sql, tuple(params))

    def _commit(self) -> None:
        with self.db._lock:  # noqa: SLF001
            self.db._conn.commit()

    # ------------------------------------------------------------- seed queue
    def seed_tasks(self, force: bool = False, max_catalogs_per_addon: int = 120) -> dict[str, Any]:
        """Queue every catalog exposed by every indexed addon."""
        items = self._rows(
            "SELECT id, addon_id, name, kind, repo_url, catalogs, types FROM items "
            "WHERE status = 'ok' ORDER BY name"
        )
        created = 0
        skipped = 0
        no_catalog = 0
        now = now_iso()
        for item in items:
            base = manifest_base(item.get("repo_url") or "")
            if not base.startswith("http"):
                no_catalog += 1
                continue
            catalogs = _json_list(item.get("catalogs"))
            if not catalogs:
                no_catalog += 1
                continue
            for catalog in catalogs[:max_catalogs_per_addon]:
                if not isinstance(catalog, dict):
                    continue
                media_type = normalize_media_type(str(catalog.get("type") or ""))
                catalog_id = str(catalog.get("id") or "").strip()
                if not media_type or not catalog_id:
                    continue
                if media_type in EXCLUDED_MEDIA_TYPES:
                    skipped += 1
                    continue
                if _skip_catalog(catalog_id, str(catalog.get("name") or "")):
                    skipped += 1
                    continue
                extra = catalog.get("extra") or []
                needs_search = any(
                    isinstance(entry, dict) and str(entry.get("name") or "") == "search" and entry.get("isRequired")
                    for entry in extra
                )
                if needs_search:
                    # A required search term means the catalog has no browsable list.
                    skipped += 1
                    continue
                url = catalog_url(base, media_type, catalog_id)
                task_id = "cat_" + _digest(url)[:20]
                exists = self._scalar("SELECT 1 FROM cache_tasks WHERE id = ?", (task_id,))
                if exists and not force:
                    skipped += 1
                    continue
                self._write(
                    "INSERT INTO cache_tasks (id, kind, url, source_name, addon_id, media_type, created_at, updated_at) "
                    "VALUES (?, 'catalog', ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET status = 'pending', updated_at = excluded.updated_at",
                    (task_id, url, item.get("name") or "", item.get("addon_id") or "", media_type, now, now),
                )
                created += 1
                # Optional genre/year/language lists (TMDB, Nuvio, Cinemeta, ...) hold
                # whole other slices of the same catalog: queue one task per option.
                entries = extra if isinstance(extra, list) else ([extra] if isinstance(extra, dict) else [])
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    key = str(entry.get("name") or "")
                    if key not in _FILTER_KEYS or entry.get("isRequired"):
                        continue
                    options = entry.get("options") or []
                    if not isinstance(options, list):
                        continue
                    for option in options[:150]:
                        label = str(option or "").strip()
                        if not label:
                            continue
                        if key == "genre" and _skip_catalog(catalog_id, label):
                            skipped += 1
                            continue
                        vurl = catalog_url(base, media_type, catalog_id, **{key: label})
                        vid = "cat_" + _digest(vurl)[:20]
                        if self._scalar("SELECT 1 FROM cache_tasks WHERE id = ?", (vid,)) and not force:
                            skipped += 1
                            continue
                        self._write(
                            "INSERT INTO cache_tasks (id, kind, url, source_name, addon_id, media_type, created_at, updated_at) "
                            "VALUES (?, 'catalog', ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(id) DO UPDATE SET status = 'pending', updated_at = excluded.updated_at",
                            (vid, vurl, item.get("name") or "", item.get("addon_id") or "", media_type, now, now),
                        )
                        created += 1
        self._commit()
        self.db.set_meta("cache_seeded_at", now)
        self.db.set_meta("cache_seed_created", str(created))
        return {"catalogs_queued": created, "duplicates_skipped": skipped, "addons_without_catalogs": no_catalog}

    # ---------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        counts = {row["status"]: row["c"] for row in self._rows("SELECT status, COUNT(*) AS c FROM cache_tasks GROUP BY status")}
        total = sum(counts.values())
        done = counts.get("done", 0)
        failed = counts.get("failed", 0)
        works_total = self._scalar(
            f"SELECT COUNT(*) FROM works WHERE media_type NOT IN {_EXCLUDED_SQL}"
        ) or 0
        works_excluded = self._scalar(
            f"SELECT COUNT(*) FROM works WHERE media_type IN {_EXCLUDED_SQL}"
        ) or 0
        episodes_total = self._scalar(
            "SELECT COUNT(*) FROM episodes e JOIN works w ON w.work_id = e.work_id "
            f"WHERE w.media_type NOT IN {_EXCLUDED_SQL}"
        ) or 0
        sources_total = self._scalar(
            "SELECT COUNT(*) FROM work_sources s JOIN works w ON w.work_id = s.work_id "
            f"WHERE w.media_type NOT IN {_EXCLUDED_SQL}"
        ) or 0
        by_type = {
            normalize_media_type(row["type"]): row["c"]
            for row in self._rows(
                f"SELECT {_TYPE_EXPR} AS type, COUNT(*) AS c FROM works "
                f"WHERE media_type NOT IN {_EXCLUDED_SQL} GROUP BY type"
            )
        }
        return {
            "tasks_total": total,
            "tasks_done": done,
            "tasks_failed": failed,
            "tasks_pending": counts.get("pending", 0) + counts.get("running", 0),
            "progress_percent": round((done / total) * 100, 2) if total else 0.0,
            "works_total": works_total,
            "works_excluded": works_excluded,
            "episodes_total": episodes_total,
            "work_sources_total": sources_total,
            "by_type": by_type,
            "excluded_types": list(EXCLUDED_MEDIA_TYPES),
            "running": bool(self._task and not self._task.done()),
            "seeded_at": self.db.get_meta("cache_seeded_at"),
            "last_error": self.db.get_meta("cache_last_error"),
            "snapshot_works": self.db.get_meta("cache_snapshot_works"),
            "autosave_every": self.settings.cache_autosave_every,
            "autosave": self._autosave_info(),
        }

    def _autosave_info(self) -> dict[str, Any]:
        raw = self.db.get_meta("cache_autosave_status") or ""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {"raw": raw}
        return data if isinstance(data, dict) else {}

    def list_works(
        self,
        q: str | None = None,
        media_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
        year: int | None = None,
        year_min: int | None = None,
        year_max: int | None = None,
        genre: str | None = None,
        min_rating: float | None = None,
        sort: str | None = None,
    ) -> dict[str, Any]:
        clauses: list[str] = [f"media_type NOT IN {_EXCLUDED_SQL}"]
        params: list[Any] = []
        if q:
            needle = q.strip()
            like = f"%{needle}%"
            nlike = f"%{normalize_title(needle)}%"
            clauses.append(
                "(title LIKE ? OR title_ar LIKE ? OR dedupe_key LIKE ? "
                "OR genres LIKE ? OR genres_ar LIKE ? OR genres_en LIKE ? "
                "OR description LIKE ?)"
            )
            params.extend([like, like, nlike, like, like, like, like])
        if media_type:
            wanted = normalize_media_type(media_type)
            clauses.append(f"{_TYPE_EXPR} = ?")
            params.append(wanted)
        if year is not None:
            clauses.append("year = ?")
            params.append(int(year))
        if year_min is not None:
            clauses.append("year >= ?")
            params.append(int(year_min))
        if year_max is not None:
            clauses.append("year <= ?")
            params.append(int(year_max))
        if genre:
            g = genre.strip().strip('%').lower()
            if g:
                like = f'%"{g}"%'
                clauses.append(
                    "(LOWER(genres) LIKE ? OR LOWER(genres_ar) LIKE ? OR LOWER(genres_en) LIKE ?)"
                )
                params.extend([like, like, like])
        if min_rating is not None:
            clauses.append("rating IS NOT NULL AND rating >= ?")
            params.append(float(min_rating))
        order_sql = "popularity DESC, rating DESC, sources_count DESC, updated_at DESC"
        if sort == "rating":
            order_sql = "(rating IS NULL), rating DESC, popularity DESC, sources_count DESC"
        elif sort == "year":
            order_sql = "(year IS NULL), year DESC, rating DESC, popularity DESC"
        elif sort == "newest":
            order_sql = "updated_at DESC, (year IS NULL), year DESC"
        where = f"WHERE {' AND '.join(clauses)}"
        total = self._scalar(f"SELECT COUNT(*) FROM works {where}", params) or 0
        rows = self._rows(
            f"SELECT * FROM works {where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            [*params, int(limit), int(offset)],
        )
        if not rows and q and offset == 0:
            rows = self._fuzzy_works(q, media_type, limit)
            total = len(rows)
        for row in rows:
            self._format_work_row(row)
        return {"total": total, "limit": limit, "offset": offset, "works": rows}

    def _fuzzy_works(self, q: str, media_type: str | None, limit: int) -> list[dict[str, Any]]:
        """Typo-tolerant title search that never loads the whole catalogue in memory."""
        import difflib

        needle = normalize_title(q.strip()).lower()
        tokens = [t for t in needle.split() if t]
        if not tokens:
            return []
        base = [f"media_type NOT IN {_EXCLUDED_SQL}"]
        bparams: list[Any] = []
        if media_type:
            base.append(f"{_TYPE_EXPR} = ?")
            bparams.append(normalize_media_type(media_type))
        candidates: dict[str, dict[str, Any]] = {}

        def add(like: str, cap: int = 2500) -> None:
            sql = (
                f"SELECT * FROM works WHERE {' AND '.join(base + ['(title LIKE ? OR dedupe_key LIKE ?)'])} "
                f"ORDER BY popularity DESC, rating DESC LIMIT ?"
            )
            try:
                for r in self._rows(sql, bparams + [like, like, cap]):
                    wid = str(r.get("work_id") or "")
                    if wid and wid not in candidates:
                        candidates[wid] = r
            except Exception:
                pass

        ordered = sorted(tokens, key=len, reverse=True)
        for tok in ordered:
            for plen in (min(len(tok), 6), 5, 4, 3):
                if plen < 3:
                    break
                if plen > len(tok):
                    continue
                add(f"%{tok[:plen]}%")
                if len(candidates) >= 30:
                    break
            if len(candidates) >= 30 or len(candidates) >= 10:
                break
        if not candidates:
            return []
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in candidates.values():
            title_n = normalize_title(str(r.get("title") or "")).lower()
            if not title_n:
                continue
            ratio = difflib.SequenceMatcher(None, needle, title_n).ratio()
            if needle in title_n or title_n in needle:
                ratio = max(ratio, 0.9)
            else:
                hits = sum(1 for t in tokens if len(t) >= 3 and t[:3] in title_n)
                if hits == len(tokens):
                    ratio = max(ratio, 0.75)
            if ratio >= 0.6:
                scored.append((ratio, r))
        scored.sort(key=lambda x: -x[0])
        return [r for _, r in scored[:limit]]

    def _format_work_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """Normalize media type and expose Arabic genres/title fields."""
        row["media_type"] = normalize_media_type(row.get("media_type"))
        if row.get("title"):
            row["title"] = clean_display_title(str(row.get("title")))
        title_ar = str(row.get("title_ar") or "")
        if title_ar and (" - (" in title_ar or " - " in title_ar and "(" in title_ar):
            # Stale Arabic title translated from a source-site row title.
            row["title_ar"] = ""
        original = _json_list(row.get("genres"))
        arabic = _json_list(row.get("genres_ar"))
        if not arabic and original:
            arabic = translate_genres([str(g) for g in original])
        english = _json_list(row.get("genres_en"))
        if not english and original:
            english = translate_genres_en([str(g) for g in original])
        row["genres_ar"] = arabic
        row["genres_en"] = english
        row["genres_original"] = original
        row["genres"] = arabic or original
        row["popularity"] = row.get("popularity") or 0
        if not row.get("title_ar") and has_arabic(row.get("title")):
            row["title_ar"] = row.get("title") or ""
        row.setdefault("title_ar", "")
        row.setdefault("overview_ar", "")
        return row

    def episodes_for(self, work_id: str, limit: int = 500, offset: int = 0) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT season, episode, title, released, source FROM episodes WHERE work_id = ? "
            "ORDER BY season, episode, source",
            (work_id,),
        )
        # Several addons report the same episode; keep one row per (season, episode)
        # and prefer a real title over placeholders such as "Episode 3".
        best: dict[tuple[int, float], dict[str, Any]] = {}
        for row in rows:
            try:
                key = (int(row.get("season") or 0), float(row.get("episode") or 0))
            except (TypeError, ValueError):
                continue
            current = best.get(key)
            if current is None:
                best[key] = row
                continue
            title = str(row.get("title") or "").strip()
            current_title = str(current.get("title") or "").strip()
            current_generic = (not current_title) or current_title.lower().startswith("episode ")
            title_generic = (not title) or title.lower().startswith("episode ")
            if current_generic and not title_generic:
                best[key] = row
        episodes = list(best.values())
        if any(int(e.get("season") or 0) >= 1 for e in episodes):
            # Season 0 rows are extras from mismatched addons; hide them.
            episodes = [e for e in episodes if int(e.get("season") or 0) >= 1]
        episodes.sort(key=lambda e: (int(e.get("season") or 0), float(e.get("episode") or 0)))
        return episodes[int(offset) : int(offset) + int(limit)]

    # ---------------------------------------------------- cleanup/localization
    def normalize_media_types(self) -> dict[str, int]:
        """Merge ``tv`` rows into ``series`` (same type) and normalize their keys."""
        rows = self._rows(
            "SELECT * FROM works WHERE media_type = 'tv' OR dedupe_key LIKE 'tv::%' ORDER BY work_id"
        )
        merged = 0
        renamed = 0
        now = now_iso()
        for row in rows:
            old_id = row["work_id"]
            old_key = row["dedupe_key"] or ""
            if old_key.startswith("tv::"):
                new_key = "series::" + old_key[4:]
            else:
                new_key = old_key
            if new_key == old_key and row.get("media_type") == "series":
                continue
            new_id = work_id_for(new_key)
            target = self._scalar("SELECT work_id FROM works WHERE work_id = ?", (new_id,)) if new_id != old_id else old_id
            if new_id != old_id and target:
                self._write(
                    "INSERT OR IGNORE INTO work_sources (work_id, addon_id, source_name, meta_id, meta_type, url, updated_at) "
                    "SELECT ?, addon_id, source_name, meta_id, CASE WHEN meta_type = 'tv' THEN 'series' ELSE meta_type END, url, updated_at "
                    "FROM work_sources WHERE work_id = ?",
                    (new_id, old_id),
                )
                self._write(
                    "INSERT OR IGNORE INTO episodes (work_id, season, episode, title, released, source, updated_at) "
                    "SELECT ?, season, episode, title, released, source, updated_at FROM episodes WHERE work_id = ?",
                    (new_id, old_id),
                )
                self._write("DELETE FROM work_sources WHERE work_id = ?", (old_id,))
                self._write("DELETE FROM episodes WHERE work_id = ?", (old_id,))
                self._write("DELETE FROM works WHERE work_id = ?", (old_id,))
                self._write(
                    "UPDATE works SET media_type = 'series', year = COALESCE(year, ?), "
                    "poster = CASE WHEN poster = '' THEN ? ELSE poster END, "
                    "description = CASE WHEN description = '' THEN ? ELSE description END, "
                    "genres = CASE WHEN genres IN ('', '[]') THEN ? ELSE genres END, "
                    "genres_ar = CASE WHEN genres_ar IN ('', '[]') THEN ? ELSE genres_ar END, "
                    "rating = COALESCE(rating, ?), "
                    "title_ar = CASE WHEN title_ar = '' THEN ? ELSE title_ar END, "
                    "overview_ar = CASE WHEN overview_ar = '' THEN ? ELSE overview_ar END, "
                    "updated_at = ? WHERE work_id = ?",
                    (
                        row.get("year"), row.get("poster") or "", row.get("description") or "",
                        row.get("genres") or "[]", row.get("genres_ar") or "[]",
                        row.get("rating"), row.get("title_ar") or "", row.get("overview_ar") or "",
                        now, new_id,
                    ),
                )
                self._refresh_counts(new_id)
                merged += 1
            else:
                self._write(
                    "UPDATE work_sources SET work_id = ?, meta_type = CASE WHEN meta_type = 'tv' THEN 'series' ELSE meta_type END "
                    "WHERE work_id = ?",
                    (new_id, old_id),
                )
                self._write("UPDATE episodes SET work_id = ? WHERE work_id = ?", (new_id, old_id))
                self._write(
                    "UPDATE works SET work_id = ?, dedupe_key = ?, media_type = 'series' WHERE work_id = ?",
                    (new_id, new_key, old_id),
                )
                self._refresh_counts(new_id)
                renamed += 1
        if rows:
            self._commit()
        return {"merged": merged, "renamed": renamed}

    def purge_excluded(self) -> dict[str, int]:
        """Remove excluded media types from works/episodes/work_sources."""
        placeholders = ", ".join("?" for _ in EXCLUDED_MEDIA_TYPES)
        params = list(EXCLUDED_MEDIA_TYPES)
        with self.db._lock:  # noqa: SLF001
            before = self.db._conn.execute(
                f"SELECT COUNT(*) FROM works WHERE media_type IN ({placeholders})", params
            ).fetchone()[0]
            work_ids = [r[0] for r in self.db._conn.execute(
                f"SELECT work_id FROM works WHERE media_type IN ({placeholders})", params
            ).fetchall()]
            for wid in work_ids:
                self.db._conn.execute("DELETE FROM episodes WHERE work_id = ?", (wid,))
                self.db._conn.execute("DELETE FROM work_sources WHERE work_id = ?", (wid,))
            self.db._conn.execute(f"DELETE FROM works WHERE media_type IN ({placeholders})", params)
            self.db._conn.commit()
        return {"purged": before, "work_ids": len(work_ids)}

    def backfill_localization(self) -> int:
        """Fill Arabic genres and Arabic titles for every work (idempotent)."""
        rows = self._rows(
            "SELECT work_id, title, genres, genres_ar, title_ar FROM works"
        )
        changed = 0
        for row in rows:
            updates: dict[str, Any] = {}
            genres = _json_list(row.get("genres"))
            genres_ar = _json_list(row.get("genres_ar"))
            if genres and not genres_ar:
                updates["genres_ar"] = json.dumps(translate_genres([str(g) for g in genres]), ensure_ascii=False)
            if not row.get("title_ar") and has_arabic(row.get("title")):
                updates["title_ar"] = row.get("title") or ""
            if not updates:
                continue
            assignments = ", ".join(f"{column} = ?" for column in updates)
            self._write(
                f"UPDATE works SET {assignments} WHERE work_id = ?",
                [*updates.values(), row["work_id"]],
            )
            changed += 1
        if changed:
            self._commit()
        return changed

    def update_work_arabic(
        self,
        work_id: str,
        title_ar: str = "",
        overview_ar: str = "",
    ) -> bool:
        """Persist Arabic fields for one work when they are still empty."""
        updates: dict[str, Any] = {}
        if title_ar:
            updates["title_ar"] = title_ar
        if overview_ar:
            updates["overview_ar"] = overview_ar
        if not updates:
            return False
        sets = []
        params: list[Any] = []
        for column, value in updates.items():
            sets.append(f"{column} = CASE WHEN {column} = '' THEN ? ELSE {column} END")
            params.append(value)
        self._write(f"UPDATE works SET {', '.join(sets)} WHERE work_id = ?", [*params, work_id])
        self._commit()
        return True

    def bootstrap_sections(self, limit: int = 20) -> list[dict[str, Any]]:
        """Sections served straight from the cache while the queue keeps filling."""
        sections: list[dict[str, Any]] = []
        picks = [
            ("trending", "الأكثر شعبية", "popularity DESC, rating DESC, sources_count DESC"),
            ("fresh", "أضيف حديثًا", "updated_at DESC"),
            ("popular", "الأكثر مصادر", "sources_count DESC, popularity DESC, rating DESC"),
        ]
        for section_id, title, order in picks:
            rows = self._rows(
                "SELECT * FROM works WHERE title != '' "
                f"AND media_type NOT IN {_EXCLUDED_SQL} ORDER BY {order} LIMIT ?",
                (int(limit),),
            )
            cards = []
            for row in rows:
                self._format_work_row(row)
                cards.append(
                    {
                        "id": row["work_id"],
                        "source": "cache",
                        "source_name": "الكاتالوج الموحد",
                        "title": row["title"],
                        "title_ar": row.get("title_ar") or "",
                        "poster": row["poster"] or "",
                        "description": row["description"] or "",
                        "overview_ar": row.get("overview_ar") or "",
                        "type": row["media_type"] or "movie",
                        "genres": row.get("genres") or [],
                        "year": row["year"],
                        "episodes": row["episode_count"],
                        "sources": row["sources_count"],
                    }
                )
            sections.append({"id": section_id, "title": title, "items": cards})
        return sections

    # ---------------------------------------------------------------- worker
    def kick(self) -> None:
        """Start the background queue worker once."""
        if self._task and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._stop = False
        self._task = loop.create_task(self._worker(), name="unified-catalog-worker")

    async def _worker(self) -> None:
        idle_rounds = 0
        while not self._stop:
            if getattr(self, "paused", False):
                await asyncio.sleep(1.0)
                continue
            try:
                result = await self.run_batch()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                self.db.set_meta("cache_last_error", f"{type(exc).__name__}: {exc}")
                await asyncio.sleep(5)
                continue
            if result["processed"] == 0:
                idle_rounds += 1
                # Save whatever is left once the queue drains, so the last partial
                # batch of new works is never lost on a restart.
                await self._maybe_autosave()
                await asyncio.sleep(min(300, 20 * idle_rounds))
                if not self.settings.cache_keep_warm and idle_rounds >= 3:
                    return
            else:
                idle_rounds = 0
                await self._maybe_autosave()
                await asyncio.sleep(0.02)

    async def _maybe_autosave(self) -> None:
        """Save and upload a fresh snapshot every ``cache_autosave_every`` new works."""
        if self._autosaving or not self.settings.cache_autosave_enabled:
            return
        every = int(self.settings.cache_autosave_every or 0)
        if every <= 0:
            return
        try:
            import time as _time

            next_try = float(self.db.get_meta("cache_autosave_next_try") or 0)
            if next_try and _time.time() < next_try:
                return
            total = int(self._scalar("SELECT COUNT(*) FROM works") or 0)
            raw = self.db.get_meta("cache_snapshot_works")
            if raw is None or raw == "":
                # First run after loading a snapshot: remember where we started.
                self.db.set_meta("cache_snapshot_works", str(total))
                return
            last_saved = int(raw or 0)
        except Exception:  # pragma: no cover - defensive
            return
        if total < last_saved:
            # Catalog shrank (excluded types purged): rebase so saving resumes.
            self.db.set_meta("cache_snapshot_works", str(total))
            last_saved = total
        dirty = self.db.get_meta("cache_autosave_dirty") == "1"
        if not dirty and total - last_saved < every:
            return
        self._autosaving = True
        self.paused = True
        started = now_iso()
        status: dict[str, Any] = {"started_at": started, "works_before": total}
        try:
            import gc

            from .cache_snapshot import export_cache
            from .remote_snapshot import upload_snapshot

            tmp_path = self.settings.cache_snapshot_path.with_suffix(".export.json.gz")
            await asyncio.sleep(0.5)
            exported = await asyncio.to_thread(export_cache, self, tmp_path)
            status["export"] = exported
            remote = await asyncio.to_thread(
                upload_snapshot, tmp_path, name=self.settings.cache_snapshot_path.name
            )
            status["remote"] = remote
            if remote.get("uploaded"):
                saved = int(self._scalar("SELECT COUNT(*) FROM works") or 0)
                self.db.set_meta("cache_snapshot_works", str(saved))
                self.db.set_meta("cache_autosave_next_try", "")
                self.db.set_meta("cache_autosave_dirty", "")
                status["works_saved"] = saved
            else:
                import time as _time

                self.db.set_meta("cache_autosave_next_try", str(_time.time() + 1800))
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        except Exception as exc:  # pragma: no cover - defensive
            status["error"] = f"{type(exc).__name__}: {exc}"
            try:
                import time as _time

                self.db.set_meta("cache_autosave_next_try", str(_time.time() + 1800))
            except Exception:
                pass
        finally:
            gc.collect()
            status["finished_at"] = now_iso()
            try:
                self.db.set_meta("cache_autosave_status", json.dumps(status))
            except Exception:
                pass
            self.paused = False
            self._autosaving = False

    async def run_batch(self, batch: int | None = None, meta_budget: int | None = None) -> dict[str, Any]:
        """Process one bounded batch of queued tasks."""
        batch = batch or max(4, self.settings.cache_concurrency * 2)
        meta_budget = meta_budget if meta_budget is not None else self.settings.cache_meta_budget
        rows = self._rows(
            "SELECT * FROM cache_tasks WHERE status IN ('pending', 'running') ORDER BY "
            "CASE kind WHEN 'catalog' THEN 0 ELSE 1 END, created_at LIMIT ?",
            (int(batch),),
        )
        if not rows:
            return {"processed": 0, "ok": 0, "failed": 0, "works_added": 0, "episodes_added": 0}

        semaphore = asyncio.Semaphore(max(1, self.settings.cache_concurrency))
        works_before = self._scalar("SELECT COUNT(*) FROM works") or 0
        episodes_before = self._scalar("SELECT COUNT(*) FROM episodes") or 0
        results: list[dict[str, Any]] = []

        async def _one(task: dict[str, Any]) -> dict[str, Any]:
            async with semaphore:
                return await self._run_task(task, meta_budget)

        for task in rows:
            self._write(
                "UPDATE cache_tasks SET status = 'running', updated_at = ? WHERE id = ?",
                (now_iso(), task["id"]),
            )
        self._commit()
        outcomes = await asyncio.gather(*(_one(task) for task in rows), return_exceptions=True)
        for task, outcome in zip(rows, outcomes):
            if isinstance(outcome, Exception):
                outcome = {"ok": False, "error": f"{type(outcome).__name__}: {outcome}", "items": 0}
            results.append(outcome)
            attempts = int(task.get("attempts") or 0) + 1
            status = "done" if outcome.get("ok") else ("failed" if attempts >= self.settings.cache_max_attempts else "pending")
            self._write(
                "UPDATE cache_tasks SET status = ?, attempts = ?, items_seen = ?, error = ?, updated_at = ? WHERE id = ?",
                (status, attempts, int(outcome.get("items") or 0), (outcome.get("error") or None), now_iso(), task["id"]),
            )
        self._commit()
        works_after = self._scalar("SELECT COUNT(*) FROM works") or 0
        episodes_after = self._scalar("SELECT COUNT(*) FROM episodes") or 0
        return {
            "processed": len(rows),
            "ok": sum(1 for r in results if r.get("ok")),
            "failed": sum(1 for r in results if not r.get("ok")),
            "works_added": works_after - works_before,
            "episodes_added": episodes_after - episodes_before,
        }

    async def _run_task(self, task: dict[str, Any], meta_budget: int) -> dict[str, Any]:
        try:
            fetched = await asyncio.wait_for(
                self.fetcher.fetch(task["url"]), timeout=self.settings.cache_task_timeout
            )
        except asyncio.TimeoutError:
            return {"ok": False, "error": "timeout", "items": 0}
        if not fetched.ok or fetched.status_code != 200:
            return {"ok": False, "error": fetched.error or f"http {fetched.status_code}", "items": 0}
        try:
            payload = json.loads(fetched.text)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid json", "items": 0}
        if not isinstance(payload, dict):
            return {"ok": False, "error": "unexpected payload", "items": 0}

        if task["kind"] == "catalog":
            metas = payload.get("metas") or []
            if not isinstance(metas, list):
                metas = []
            parsed = parse_catalog_url(task["url"])
            skip = parsed[3] if parsed else 0
            has_filter = bool(parsed[5]) if parsed else False
            queued_meta = 0
            stats = {"new": 0}
            for meta in metas:
                if not isinstance(meta, dict):
                    continue
                self._upsert_work(meta, task, stats=stats)
                if (
                    skip == 0
                    and not has_filter
                    and queued_meta < meta_budget
                    and normalize_media_type(str(meta.get("type") or "")) in ("series", "anime")
                ):
                    queued_meta += self._queue_meta(meta, task)
            self._commit()
            # Stremio catalogs paginate with /skip=N.json; keep walking while the
            # pages bring real new works so the catalog grows as deep as the addon goes.
            next_skip = skip + max(len(metas), 1)
            if (
                len(metas) >= 10
                and stats["new"] >= 1
                and next_skip <= self.settings.cache_max_skip
            ):
                self._queue_catalog_page(task, next_skip)
            return {"ok": True, "error": None, "items": len(metas)}
        # kind == 'meta'
        meta = payload.get("meta") or {}
        if not isinstance(meta, dict):
            return {"ok": False, "error": "no meta", "items": 0}
        added = self._upsert_work(meta, task, keep_task_source=True)
        episodes = self._store_episodes(meta, task)
        self._commit()
        return {"ok": True, "error": None, "items": len(episodes), "work": added}

    # ------------------------------------------------------------ row writers
    def _queue_meta(self, meta: dict[str, Any], task: dict[str, Any]) -> int:
        base = manifest_base(task["url"].split("/catalog/")[0]) if "/catalog/" in task["url"] else ""
        if not base.startswith("http"):
            return 0
        media_type = str(meta.get("type") or "")
        meta_id = str(meta.get("id") or "")
        if not media_type or not meta_id:
            return 0
        url = meta_url(base, media_type, meta_id)
        task_id = "met_" + _digest(url)[:20]
        exists = self._scalar("SELECT 1 FROM cache_tasks WHERE id = ?", (task_id,))
        if exists:
            return 0
        now = now_iso()
        self._write(
            "INSERT OR IGNORE INTO cache_tasks (id, kind, url, source_name, addon_id, media_type, meta_id, created_at, updated_at) "
            "VALUES (?, 'meta', ?, ?, ?, ?, ?, ?, ?)",
            (task_id, url, task.get("source_name") or "", task.get("addon_id") or "", media_type, meta_id, now, now),
        )
        return 1

    def _queue_catalog_page(self, task: dict[str, Any], skip: int) -> bool:
        parsed = parse_catalog_url(task["url"])
        if not parsed:
            return False
        base, media_type, catalog_id, _, _, options = parsed
        url = catalog_url(base, media_type, catalog_id, skip=skip, **options)
        task_id = "cat_" + _digest(url)[:20]
        if self._scalar("SELECT 1 FROM cache_tasks WHERE id = ?", (task_id,)):
            return False
        now = now_iso()
        self._write(
            "INSERT OR IGNORE INTO cache_tasks (id, kind, url, source_name, addon_id, media_type, created_at, updated_at) "
            "VALUES (?, 'catalog', ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                url,
                task.get("source_name") or "",
                task.get("addon_id") or "",
                task.get("media_type") or media_type,
                now,
                now,
            ),
        )
        return True

    def _upsert_work(self, meta: dict[str, Any], task: dict[str, Any], keep_task_source: bool = False, stats: dict[str, int] | None = None) -> str:
        title = clean_display_title(str(meta.get("name") or meta.get("title") or "").strip())
        media_type = normalize_media_type(str(meta.get("type") or task.get("media_type") or ""))
        meta_id = str(meta.get("id") or task.get("meta_id") or "").strip()
        if not title or is_junk_title(title):
            return ""
        if media_type in EXCLUDED_MEDIA_TYPES:
            # Excluded types stay out of the cache entirely.
            return ""
        year = parse_year(meta.get("releaseInfo"), meta.get("year"))
        key = dedupe_key(title, year, media_type)
        work_id = work_id_for(key)
        if stats is not None:
            existing = self._scalar("SELECT 1 FROM works WHERE work_id = ?", (work_id,))
            if not existing:
                stats["new"] = stats.get("new", 0) + 1
        poster = str(meta.get("poster") or meta.get("background") or "").strip()
        description = str(meta.get("description") or "").strip()[:2000]
        genres = meta.get("genres") or meta.get("genre") or []
        genres = [str(g) for g in genres] if isinstance(genres, list) else []
        genres_ar = translate_genres(genres)
        genres_en = translate_genres_en(genres)
        title_ar = str(meta.get("title_ar") or (title if has_arabic(title) else "")).strip()
        overview_ar = str(meta.get("overview_ar") or "").strip()
        rating = meta.get("imdbRating")
        if rating in (None, ""):
            rating = meta.get("rating")
        try:
            rating = float(rating) if rating not in (None, "") else None
        except (TypeError, ValueError):
            rating = None
        if rating is not None:
            if rating > 10:
                rating = rating / 10.0
            if rating > 10:
                rating = 10.0
        popularity = meta.get("popularity")
        try:
            popularity = float(popularity) if popularity not in (None, "") else None
        except (TypeError, ValueError):
            popularity = None
        if popularity is None:
            popularity = float(meta.get("vote_count") or 0) or 0.0
        imdb_id = str(meta.get("imdb_id") or "").strip()
        tmdb_id = str(meta.get("tmdb_id") or "").strip()
        anilist_id = str(meta.get("anilist_id") or "").strip()
        now = now_iso()
        self._write(
            "INSERT INTO works (work_id, dedupe_key, title, year, media_type, poster, description, genres, rating, popularity, imdb_id, tmdb_id, anilist_id, title_ar, overview_ar, genres_ar, genres_en, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(work_id) DO UPDATE SET "
            "year = COALESCE(works.year, excluded.year), "
            "poster = CASE WHEN works.poster = '' THEN excluded.poster ELSE works.poster END, "
            "description = CASE WHEN works.description = '' THEN excluded.description ELSE works.description END, "
            "genres = CASE WHEN works.genres IN ('', '[]') THEN excluded.genres ELSE works.genres END, "
            "genres_ar = CASE WHEN works.genres_ar IN ('', '[]') THEN excluded.genres_ar ELSE works.genres_ar END, "
            "title_ar = CASE WHEN works.title_ar = '' THEN excluded.title_ar ELSE works.title_ar END, "
            "overview_ar = CASE WHEN works.overview_ar = '' THEN excluded.overview_ar ELSE works.overview_ar END, "
            "popularity = COALESCE(works.popularity, excluded.popularity), "
            "genres_en = CASE WHEN works.genres_en IN ('', '[]') THEN excluded.genres_en ELSE works.genres_en END, "
            "rating = COALESCE(works.rating, excluded.rating), "
            "imdb_id = CASE WHEN works.imdb_id = '' THEN excluded.imdb_id ELSE works.imdb_id END, "
            "tmdb_id = CASE WHEN works.tmdb_id = '' THEN excluded.tmdb_id ELSE works.tmdb_id END, "
            "anilist_id = CASE WHEN works.anilist_id = '' THEN excluded.anilist_id ELSE works.anilist_id END, "
            "updated_at = excluded.updated_at",
            (work_id, key, title, year, media_type, poster, description, json.dumps(genres), rating, popularity if popularity is not None else 0.0, imdb_id, tmdb_id, anilist_id, title_ar, overview_ar, json.dumps(genres_ar, ensure_ascii=False), json.dumps(genres_en, ensure_ascii=False), now),
        )
        if meta_id:
            source_url = ""
            base = manifest_base(task["url"].split("/catalog/")[0]) if "/catalog/" in task["url"] else ""
            if base.startswith("http"):
                source_url = f"{base}/meta/{media_type}/{meta_id}.json"
            self._write(
                "INSERT INTO work_sources (work_id, addon_id, source_name, meta_id, meta_type, url, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(work_id, addon_id, meta_id) DO UPDATE SET updated_at = excluded.updated_at",
                (
                    work_id,
                    task.get("addon_id") or task.get("source_name") or "",
                    task.get("source_name") or "",
                    meta_id,
                    media_type,
                    source_url,
                    now,
                ),
            )
        self._refresh_counts(work_id)
        return work_id

    def _refresh_counts(self, work_id: str) -> None:
        sources = self._scalar("SELECT COUNT(*) FROM work_sources WHERE work_id = ?", (work_id,)) or 0
        episodes = self._scalar("SELECT COUNT(*) FROM episodes WHERE work_id = ?", (work_id,)) or 0
        self._write(
            "UPDATE works SET sources_count = ?, episode_count = ? WHERE work_id = ?",
            (sources, episodes, work_id),
        )

    def _store_episodes(self, meta: dict[str, Any], task: dict[str, Any]) -> list[dict[str, Any]]:
        title = str(meta.get("name") or meta.get("title") or "").strip()
        media_type = normalize_media_type(str(meta.get("type") or ""))
        key = dedupe_key(title, parse_year(meta.get("releaseInfo"), meta.get("year")), media_type)
        work_id = work_id_for(key)
        if not self._scalar("SELECT 1 FROM works WHERE work_id = ?", (work_id,)):
            return []
        videos = meta.get("videos") or []
        if not isinstance(videos, list):
            return []
        now = now_iso()
        stored: list[dict[str, Any]] = []
        for video in videos:
            if not isinstance(video, dict):
                continue
            season = video.get("season")
            episode = video.get("episode") or video.get("number")
            try:
                season_i = int(season if season is not None else 0)
            except (TypeError, ValueError):
                season_i = 0
            try:
                episode_f = float(episode if episode is not None else 0)
            except (TypeError, ValueError):
                continue
            if episode_f <= 0:
                continue
            label = str(video.get("name") or video.get("title") or f"{season_i}x{episode_f:g}")[:300]
            released = str(video.get("released") or video.get("firstAired") or "")[:40]
            source = task.get("addon_id") or task.get("source_name") or ""
            self._write(
                "INSERT INTO episodes (work_id, season, episode, title, released, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(work_id, season, episode, source) DO UPDATE SET title = excluded.title, updated_at = excluded.updated_at",
                (work_id, season_i, episode_f, label, released, source, now),
            )
            stored.append({"season": season_i, "episode": episode_f})
        self._refresh_counts(work_id)
        return stored

    # ------------------------------------------------------------------ stop
    async def stop(self) -> None:
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
