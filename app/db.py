"""SQLite storage with FTS5 full-text search."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .classify import classify_item
from .models import ParsedItem

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'auto',
    name TEXT,
    category TEXT,
    discovered_from TEXT,
    role TEXT NOT NULL DEFAULT 'source',
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    http_status INTEGER,
    item_count INTEGER NOT NULL DEFAULT 0,
    last_scanned_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_repos_status ON repos(status);
CREATE INDEX IF NOT EXISTS idx_repos_kind ON repos(kind);

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    repo_url TEXT NOT NULL,
    kind TEXT NOT NULL,
    addon_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    logo TEXT NOT NULL DEFAULT '',
    homepage TEXT NOT NULL DEFAULT '',
    types TEXT NOT NULL DEFAULT '[]',
    catalogs TEXT NOT NULL DEFAULT '[]',
    sources TEXT NOT NULL DEFAULT '[]',
    resources TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}',
    stream_support INTEGER NOT NULL DEFAULT 0,
    catalog_count INTEGER NOT NULL DEFAULT 0,
    source_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    error TEXT,
    filename TEXT NOT NULL DEFAULT '',
    lang TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '',
    raw TEXT NOT NULL DEFAULT '{}',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_repo ON items(repo_id);
CREATE INDEX IF NOT EXISTS idx_items_kind ON items(kind);
CREATE INDEX IF NOT EXISTS idx_items_addon_id ON items(addon_id);
CREATE INDEX IF NOT EXISTS idx_items_name ON items(name COLLATE NOCASE);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    id UNINDEXED,
    name,
    description,
    addon_id,
    repo_url,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS scans (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    repos_total INTEGER NOT NULL DEFAULT 0,
    repos_done INTEGER NOT NULL DEFAULT 0,
    repos_ok INTEGER NOT NULL DEFAULT 0,
    repos_failed INTEGER NOT NULL DEFAULT 0,
    repos_proxy INTEGER NOT NULL DEFAULT 0,
    items_total INTEGER NOT NULL DEFAULT 0,
    discovered INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS http_cache (
    url TEXT PRIMARY KEY,
    status_code INTEGER NOT NULL,
    body TEXT NOT NULL,
    headers TEXT NOT NULL DEFAULT '{}',
    etag TEXT,
    last_modified TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resolver_cache (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resolve_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    input TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    quality TEXT,
    link_type TEXT,
    attempts TEXT NOT NULL DEFAULT '[]',
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_resolve_log_created ON resolve_log(created_at);

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def repo_id_for(url: str) -> str:
    return "repo_" + hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:20]


def item_id_for(kind: str, repo_url: str, addon_id: str) -> str:
    raw = f"{kind}|{repo_url.strip()}|{addon_id.strip()}"
    return "itm_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _json_loads(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _fts_query(q: str) -> str:
    tokens = re.findall(r"[\w\u0600-\u06FF]+", q.lower())
    tokens = [t for t in tokens if t][:12]
    if not tokens:
        return ""
    return " ".join('"' + t.replace('"', '""') + '"*' for t in tokens)


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(items)").fetchall()}
        if "classification" not in cols:
            self._conn.execute("ALTER TABLE items ADD COLUMN classification TEXT NOT NULL DEFAULT ''")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_items_classification ON items(classification)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_classification ON items(classification)"
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ repos

    def upsert_repo(
        self,
        url: str,
        kind: str = "auto",
        name: str | None = None,
        category: str | None = None,
        discovered_from: str | None = None,
        role: str = "source",
    ) -> str:
        url = url.strip()
        rid = repo_id_for(url)
        now = now_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM repos WHERE id = ? OR url = ?", (rid, url)).fetchone()
            if row:
                if kind and kind != "auto" and row["kind"] == "auto":
                    self._conn.execute("UPDATE repos SET kind = ?, updated_at = ? WHERE id = ?", (kind, now, row["id"]))
                if category and not row["category"]:
                    self._conn.execute("UPDATE repos SET category = ?, updated_at = ? WHERE id = ?", (category, now, row["id"]))
                if name and not row["name"]:
                    self._conn.execute("UPDATE repos SET name = ?, updated_at = ? WHERE id = ?", (name, now, row["id"]))
                self._conn.commit()
                return row["id"]
            self._conn.execute(
                """INSERT INTO repos
                   (id, url, kind, name, category, discovered_from, role, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (rid, url, kind or "auto", name, category, discovered_from, role, now, now),
            )
            self._conn.commit()
        return rid

    def update_repo(self, repo_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [repo_id]
        with self._lock:
            self._conn.execute(f"UPDATE repos SET {cols} WHERE id = ?", values)
            self._conn.commit()

    def get_repo(self, repo_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
        return dict(row) if row else None

    def get_repo_by_url(self, url: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM repos WHERE url = ?", (url,)).fetchone()
        return dict(row) if row else None

    def list_repos(
        self,
        status: str | None = None,
        kind: str | None = None,
        role: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status = ?")
            params.append(status)
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if role:
            where.append("role = ?")
            params.append(role)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) FROM repos{clause}", params).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT * FROM repos{clause} ORDER BY item_count DESC, url COLLATE NOCASE LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
        return total, [dict(r) for r in rows]

    def count_repos(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM repos").fetchone()[0]

    def existing_repo_urls(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT url FROM repos").fetchall()
        return {r["url"] for r in rows}

    # ------------------------------------------------------------------ items

    def replace_repo_items(
        self,
        repo: dict[str, Any],
        items: Iterable[ParsedItem],
        status: str = "ok",
        error: str | None = None,
    ) -> tuple[int, int]:
        items = list(items)
        now = now_iso()
        seen_ids: list[str] = []
        with self._lock:
            for item in items:
                iid = item_id_for(item.kind, repo["url"], item.addon_id)
                seen_ids.append(iid)
                self._conn.execute(
                    """INSERT INTO items (
                           id, repo_id, repo_url, kind, addon_id, name, description, version, author,
                           logo, homepage, types, catalogs, sources, resources, meta, stream_support,
                           catalog_count, source_count, status, error, filename, lang, classification, raw,
                           first_seen, last_seen, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                           repo_id=excluded.repo_id,
                           repo_url=excluded.repo_url,
                           kind=excluded.kind,
                           addon_id=excluded.addon_id,
                           name=excluded.name,
                           description=excluded.description,
                           version=excluded.version,
                           author=excluded.author,
                           logo=excluded.logo,
                           homepage=excluded.homepage,
                           types=excluded.types,
                           catalogs=excluded.catalogs,
                           sources=excluded.sources,
                           resources=excluded.resources,
                           meta=excluded.meta,
                           stream_support=excluded.stream_support,
                           catalog_count=excluded.catalog_count,
                           source_count=excluded.source_count,
                           status=excluded.status,
                           error=excluded.error,
                           filename=excluded.filename,
                           lang=excluded.lang,
                           classification=excluded.classification,
                           raw=excluded.raw,
                           last_seen=excluded.last_seen,
                           updated_at=excluded.updated_at""",
                    (
                        iid,
                        repo["id"],
                        repo["url"],
                        item.kind,
                        item.addon_id,
                        item.name,
                        item.description,
                        item.version,
                        item.author,
                        item.logo,
                        item.homepage,
                        json.dumps(item.types, ensure_ascii=False),
                        json.dumps(item.catalogs, ensure_ascii=False),
                        json.dumps(item.sources, ensure_ascii=False),
                        json.dumps(item.resources, ensure_ascii=False),
                        json.dumps(item.meta, ensure_ascii=False),
                        1 if item.stream_support else 0,
                        item.catalog_count,
                        item.source_count,
                        status,
                        error,
                        item.filename,
                        item.lang,
                        classify_item(
                            {
                                "kind": item.kind,
                                "addon_id": item.addon_id,
                                "name": item.name,
                                "filename": item.filename,
                                "description": item.description,
                                "meta": item.meta,
                            },
                            {"status": "ok"},
                        )["classification"],
                        json.dumps(item.raw, ensure_ascii=False),
                        now,
                        now,
                        now,
                    ),
                )
                self._conn.execute("DELETE FROM items_fts WHERE id = ?", (iid,))
                self._conn.execute(
                    "INSERT INTO items_fts (id, name, description, addon_id, repo_url) VALUES (?, ?, ?, ?, ?)",
                    (iid, item.name, item.description, item.addon_id, repo["url"]),
                )

            # Remove stale items of this repo that disappeared from the manifest.
            placeholders = ",".join("?" for _ in seen_ids) if seen_ids else ""
            if seen_ids:
                stale = self._conn.execute(
                    f"SELECT id FROM items WHERE repo_id = ? AND id NOT IN ({placeholders})",
                    [repo["id"]] + seen_ids,
                ).fetchall()
            else:
                stale = self._conn.execute(
                    "SELECT id FROM items WHERE repo_id = ?", (repo["id"],)
                ).fetchall()
            for row in stale:
                self._conn.execute("DELETE FROM items WHERE id = ?", (row["id"],))
                self._conn.execute("DELETE FROM items_fts WHERE id = ?", (row["id"],))

            self._conn.execute(
                """UPDATE repos SET kind = COALESCE(NULLIF(?, 'auto'), kind), status = ?, error = ?,
                       item_count = ?, updated_at = ?, last_scanned_at = ? WHERE id = ?""",
                (
                    repo.get("kind") or "auto",
                    status,
                    error,
                    len(seen_ids),
                    now,
                    now,
                    repo["id"],
                ),
            )
            self._conn.commit()
        return len(seen_ids), len(stale)

    def clear_repo_items(self, repo_id: str) -> int:
        with self._lock:
            rows = self._conn.execute("SELECT id FROM items WHERE repo_id = ?", (repo_id,)).fetchall()
            for row in rows:
                self._conn.execute("DELETE FROM items_fts WHERE id = ?", (row["id"],))
            self._conn.execute("DELETE FROM items WHERE repo_id = ?", (repo_id,))
            self._conn.commit()
        return len(rows)

    def count_items(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]

    def _row_to_item(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["types"] = _json_loads(data.get("types"), [])
        data["catalogs"] = _json_loads(data.get("catalogs"), [])
        data["sources"] = _json_loads(data.get("sources"), [])
        data["resources"] = _json_loads(data.get("resources"), [])
        data["meta"] = _json_loads(data.get("meta"), {})
        data["stream_support"] = bool(data.get("stream_support"))
        return data

    def get_work(self, work_id: str) -> dict[str, Any] | None:
        if not work_id:
            return None
        wid = str(work_id).strip()
        with self._lock:
            row = self._conn.execute("SELECT * FROM works WHERE work_id = ? LIMIT 1", (wid,)).fetchone()
        return dict(row) if row else None

    def get_work_by_tmdb(self, tmdb_id: str) -> dict[str, Any] | None:
        if not tmdb_id:
            return None
        tid = str(tmdb_id).strip()
        candidates = [tid]
        if not tid.lower().startswith("tmdb:"):
            candidates.append("tmdb:" + tid)
        else:
            candidates.append(tid.split(":", 1)[-1].strip())
        with self._lock:
            row = None
            for cand in candidates:
                row = self._conn.execute(
                    "SELECT * FROM works WHERE tmdb_id = ? LIMIT 1", (cand,)
                ).fetchone()
                if row:
                    break
            if row is None:
                # Fallback: substring match in case the stored value has a prefix/suffix.
                like = f"%{tid}%"
                row = self._conn.execute(
                    "SELECT * FROM works WHERE tmdb_id LIKE ? LIMIT 1", (like,)
                ).fetchone()
        return dict(row) if row else None

    def get_item(self, item_id: str, include_raw: bool = True) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if not row:
                row = self._conn.execute(
                    "SELECT * FROM items WHERE addon_id = ? ORDER BY name COLLATE NOCASE LIMIT 1",
                    (item_id,),
                ).fetchone()
            if not row:
                return None
            item = self._row_to_item(row)
            repo = self._conn.execute("SELECT * FROM repos WHERE id = ?", (item["repo_id"],)).fetchone()
        if not include_raw:
            item.pop("raw", None)
        item["repo"] = dict(repo) if repo else None
        return item

    def list_items(
        self,
        kind: str | None = None,
        status: str | None = None,
        repo_url: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_raw: bool = False,
    ) -> tuple[int, list[dict[str, Any]]]:
        where: list[str] = []
        params: list[Any] = []
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if status:
            where.append("status = ?")
            params.append(status)
        if repo_url:
            where.append("repo_url = ?")
            params.append(repo_url)
        if q:
            where.append("(name LIKE ? OR description LIKE ? OR addon_id LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like, like])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) FROM items{clause}", params).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT * FROM items{clause} ORDER BY name COLLATE NOCASE, addon_id LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
        return total, [self._row_to_item(r) for r in rows]

    def search(
        self,
        q: str,
        limit: int = 20,
        offset: int = 0,
        kind: str | None = None,
        status: str | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        match = _fts_query(q)
        filters: list[str] = []
        filter_params: list[Any] = []
        if kind:
            filters.append("i.kind = ?")
            filter_params.append(kind)
        if status:
            filters.append("i.status = ?")
            filter_params.append(status)
        filter_clause = (" AND " + " AND ".join(filters)) if filters else ""

        if match:
            try:
                with self._lock:
                    total = self._conn.execute(
                        f"""SELECT COUNT(*) FROM items_fts f JOIN items i ON i.id = f.id
                            WHERE items_fts MATCH ?{filter_clause}""",
                        [match] + filter_params,
                    ).fetchone()[0]
                    rows = self._conn.execute(
                        f"""SELECT i.*, snippet(items_fts, 1, '[', ']', '…', 12) AS snippet
                            FROM items_fts f JOIN items i ON i.id = f.id
                            WHERE items_fts MATCH ?{filter_clause}
                            ORDER BY bm25(items_fts) LIMIT ? OFFSET ?""",
                        [match] + filter_params + [limit, offset],
                    ).fetchall()
                if total or not q.strip():
                    return total, [self._row_to_item(r) for r in rows]
            except sqlite3.OperationalError:
                pass

        # Fallback: substring match (also helps with partial Arabic words).
        return self.list_items(q=q.strip(), limit=limit, offset=offset, kind=kind, status=status)

    # ------------------------------------------------------------ classification

    def set_item_classification(self, item_id: str, classification: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE items SET classification = ?, updated_at = ? WHERE id = ?",
                (classification, now_iso(), item_id),
            )
            self._conn.commit()

    def classification_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT CASE WHEN classification = '' THEN 'unclassified' ELSE classification END AS c, COUNT(*) AS n FROM items GROUP BY c"
            ).fetchall()
        return {r["c"]: r["n"] for r in rows}

    # ------------------------------------------------------------ resolver cache

    def get_resolver_cache(self, key: str, now: float) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload, expires_at FROM resolver_cache WHERE key = ?", (key,)
            ).fetchone()
        if not row or row["expires_at"] <= now:
            return None
        try:
            payload = json.loads(row["payload"])
        except ValueError:
            return None
        payload["expires_at"] = row["expires_at"]
        return payload

    def put_resolver_cache(self, key: str, payload: dict[str, Any], expires_at: float) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO resolver_cache (key, payload, expires_at, created_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET payload=excluded.payload, expires_at=excluded.expires_at, created_at=excluded.created_at""",
                (key, json.dumps(payload, ensure_ascii=False), expires_at, now_iso()),
            )
            self._conn.commit()

    def purge_resolver_cache(self, now: float) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM resolver_cache WHERE expires_at <= ?", (now,))
            self._conn.commit()
        return cur.rowcount

    def purge_embed_resolver_cache(self) -> int:
        """Remove stale cache entries whose final type was only an embed page."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM resolver_cache WHERE payload LIKE ?", ('%"type": "embed"%',)
            )
            self._conn.commit()
        return cur.rowcount

    def add_resolve_log(
        self,
        input_data: dict[str, Any],
        attempts: list[dict[str, Any]],
        ok: bool,
        source: str | None = None,
        quality: str | None = None,
        link_type: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO resolve_log (created_at, input, ok, source, quality, link_type, attempts, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    now_iso(),
                    json.dumps(input_data, ensure_ascii=False),
                    1 if ok else 0,
                    source,
                    quality,
                    link_type,
                    json.dumps(attempts, ensure_ascii=False),
                    error,
                ),
            )
            self._conn.commit()

    def resolve_log_summary(self, limit: int = 20) -> dict[str, Any]:
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM resolve_log").fetchone()[0]
            failed = self._conn.execute("SELECT COUNT(*) FROM resolve_log WHERE ok = 0").fetchone()[0]
            rows = self._conn.execute(
                "SELECT * FROM resolve_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            data["input"] = _json_loads(data.get("input"), {})
            data["attempts"] = _json_loads(data.get("attempts"), [])
            data["ok"] = bool(data["ok"])
            out.append(data)
        return {"total": total, "failed": failed, "recent": out}

    # ------------------------------------------------------------------ meta

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO app_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self._conn.commit()

    # ------------------------------------------------------------------ scans

    def create_scan(self, scan_id: str) -> str:
        now = now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT INTO scans (id, started_at, status) VALUES (?, ?, 'running')",
                (scan_id, now),
            )
            self._conn.commit()
        return scan_id

    def update_scan(self, scan_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [scan_id]
        with self._lock:
            self._conn.execute(f"UPDATE scans SET {cols} WHERE id = ?", values)
            self._conn.commit()

    def get_scan(self, scan_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        return dict(row) if row else None

    def get_latest_scan(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM scans ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def count_scans(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0]

    # ------------------------------------------------------------------ cache

    def get_cache(self, url: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM http_cache WHERE url = ?", (url,)).fetchone()
        return dict(row) if row else None

    def put_cache(
        self,
        url: str,
        status_code: int,
        body: str,
        headers: dict[str, str],
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO http_cache (url, status_code, body, headers, etag, last_modified, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(url) DO UPDATE SET
                       status_code=excluded.status_code, body=excluded.body, headers=excluded.headers,
                       etag=excluded.etag, last_modified=excluded.last_modified, fetched_at=excluded.fetched_at""",
                (url, status_code, body, json.dumps(headers), etag, last_modified, now_iso()),
            )
            self._conn.commit()

    def touch_cache(self, url: str, status_code: int = 200, body: str | None = None, headers: dict[str, str] | None = None) -> None:
        with self._lock:
            if body is not None:
                self._conn.execute(
                    "UPDATE http_cache SET fetched_at = ?, status_code = ?, body = ?, headers = COALESCE(?, headers) WHERE url = ?",
                    (now_iso(), status_code, body, json.dumps(headers) if headers else None, url),
                )
            else:
                self._conn.execute(
                    "UPDATE http_cache SET fetched_at = ? WHERE url = ?", (now_iso(), url)
                )
            self._conn.commit()

    # ------------------------------------------------------------------ stats

    def stats(self) -> dict[str, Any]:
        with self._lock:
            c = self._conn
            repos_total = c.execute("SELECT COUNT(*) FROM repos").fetchone()[0]
            repo_by_status = {
                r["status"]: r["n"]
                for r in c.execute("SELECT status, COUNT(*) AS n FROM repos GROUP BY status").fetchall()
            }
            repo_by_kind = {
                r["kind"]: r["n"]
                for r in c.execute("SELECT kind, COUNT(*) AS n FROM repos GROUP BY kind").fetchall()
            }
            repo_by_category = {
                r["category"] or "uncategorized": r["n"]
                for r in c.execute("SELECT category, COUNT(*) AS n FROM repos GROUP BY category").fetchall()
            }
            items_total = c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            item_by_kind = {
                r["kind"]: r["n"]
                for r in c.execute("SELECT kind, COUNT(*) AS n FROM items GROUP BY kind").fetchall()
            }
            item_by_status = {
                r["status"]: r["n"]
                for r in c.execute("SELECT status, COUNT(*) AS n FROM items GROUP BY status").fetchall()
            }
            agg = c.execute(
                """SELECT COALESCE(SUM(catalog_count), 0) AS catalogs,
                          COALESCE(SUM(source_count), 0) AS sources,
                          COALESCE(SUM(stream_support), 0) AS stream_addons
                   FROM items"""
            ).fetchone()
            top_repos = [
                dict(r)
                for r in c.execute(
                    """SELECT url, kind, status, item_count, last_scanned_at, error FROM repos
                       WHERE item_count > 0 ORDER BY item_count DESC LIMIT 10"""
                ).fetchall()
            ]
        return {
            "repos_total": repos_total,
            "repos_by_status": {
                "ok": repo_by_status.get("ok", 0),
                "failed": repo_by_status.get("failed", 0),
                "proxy_required": repo_by_status.get("proxy_required", 0),
                "pending": repo_by_status.get("pending", 0),
            },
            "repos_by_kind": repo_by_kind,
            "repos_by_category": repo_by_category,
            "items_total": items_total,
            "items_by_kind": item_by_kind,
            "items_by_status": item_by_status,
            "catalogs_total": int(agg["catalogs"]),
            "viewing_sources_total": int(agg["sources"]),
            "stream_addons_total": int(agg["stream_addons"]),
            "scans_total": self.count_scans(),
            "latest_scan": self.get_latest_scan(),
            "top_repos": top_repos,
        }

    def export_data(self) -> dict[str, Any]:
        with self._lock:
            repos = [dict(r) for r in self._conn.execute("SELECT * FROM repos ORDER BY url").fetchall()]
            rows = self._conn.execute("SELECT * FROM items ORDER BY name COLLATE NOCASE").fetchall()
        items = []
        for row in rows:
            item = self._row_to_item(row)
            items.append(item)
        return {
            "generated_at": now_iso(),
            "stats": self.stats(),
            "repos": repos,
            "items": items,
        }
