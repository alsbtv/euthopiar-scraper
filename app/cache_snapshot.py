"""Persist the unified catalog cache so it survives a container restart.

Render Free has an ephemeral disk and 512 MB of RAM, so the built catalog ships
inside the repository as a gzipped JSONL file (``app/data/cache_snapshot.json.gz``)
and is streamed back into SQLite at startup, one batch at a time.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

from .catalog import UnifiedCatalog
from .db import now_iso

TABLES = ("works", "work_sources", "episodes")
BATCH = 1000


def export_cache(catalog: UnifiedCatalog, path: str | Path) -> dict[str, Any]:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    counts = {table: 0 for table in TABLES}
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as handle:
        handle.write(json.dumps({"version": 2, "tables": list(TABLES), "generated_at": now_iso()}) + "\n")
        for table in TABLES:
            # Keyset pagination: walk rowid forward so pages stay small and fast
            # even with hundreds of thousands of rows.
            last_rowid = 0
            while True:
                rows = catalog._rows(  # noqa: SLF001 - intentional exporter
                    f"SELECT rowid AS _rid, * FROM {table} WHERE rowid > ? ORDER BY rowid LIMIT ?",
                    (last_rowid, BATCH),
                )
                if not rows:
                    break
                for row in rows:
                    last_rowid = int(row.pop("_rid", last_rowid) or last_rowid)
                    handle.write(json.dumps({"t": table, "r": row}, ensure_ascii=False, separators=(",", ":")))
                    handle.write("\n")
                counts[table] += len(rows)
                rows = None
    return {"path": str(path), "bytes": path.stat().st_size, "rows": counts}


def load_cache(catalog: UnifiedCatalog, path: str | Path, force: bool = False) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return {"loaded": False, "reason": "snapshot missing", "path": str(path)}
    existing = catalog._scalar("SELECT COUNT(*) FROM works")  # noqa: SLF001
    if existing and not force:
        return {"loaded": False, "reason": "cache already populated", "works": existing}

    inserted = {table: 0 for table in TABLES}
    batch: list[tuple[str, list[dict[str, Any]]]] = []
    # Use the live table columns so older snapshots without new columns still load.
    columns: dict[str, list[str]] = {
        table: [row[1] for row in catalog.db._conn.execute(f"PRAGMA table_info({table})").fetchall()]  # noqa: SLF001
        for table in TABLES
    }
    statements: dict[str, str] = {
        table: f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
        for table, cols in columns.items()
    }
    defaults = {"genres_ar": "[]"}

    def _row_tuple(row: dict[str, Any], cols: list[str]) -> tuple[Any, ...]:
        return tuple(row.get(col, defaults.get(col, "")) for col in cols)

    def flush() -> None:
        nonlocal batch
        for table, rows in batch:
            cols = columns[table]
            sql = statements[table]
            payload = [_row_tuple(row, cols) for row in rows]
            with catalog.db._lock:  # noqa: SLF001 - shared connection by design
                catalog.db._conn.executemany(sql, payload)
            inserted[table] += len(rows)
        batch = []
        with catalog.db._lock:  # noqa: SLF001
            catalog.db._conn.commit()

    pending: dict[str, list[dict[str, Any]]] = {table: [] for table in TABLES}
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        header = json.loads(handle.readline() or "{}")
        for line in handle:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            table = record.get("t")
            row = record.get("r")
            if table not in pending or not isinstance(row, dict) or not row:
                continue
            pending[table].append(row)
            if len(pending[table]) >= BATCH:
                batch.append((table, pending[table]))
                pending[table] = []
                flush()
    for table in TABLES:
        if pending[table]:
            batch.append((table, pending[table]))
            pending[table] = []
    flush()
    catalog.db.set_meta("cache_snapshot_generated_at", str(header.get("generated_at") or ""))
    # Autosave counts new works from the snapshot we just loaded, so the first
    # save happens exactly ``cache_autosave_every`` works after a restart.
    catalog.db.set_meta("cache_snapshot_works", str(inserted.get("works", 0)))
    return {"loaded": True, "rows": inserted, "path": str(path)}
