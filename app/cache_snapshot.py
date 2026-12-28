"""Persist the unified catalog cache so it survives a container restart.

Render Free has an ephemeral disk, so the built catalog is exported to a gzip file
that ships inside the repository (``app/data/cache_snapshot.json.gz``) and is loaded
at startup when the local database is empty.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

from .catalog import UnifiedCatalog

TABLES = ("works", "work_sources", "episodes")
BATCH = 2000


def export_cache(catalog: UnifiedCatalog, path: str | Path) -> dict[str, Any]:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"version": 1, "tables": {}}
    for table in TABLES:
        rows = catalog._rows(f"SELECT * FROM {table}")  # noqa: SLF001 - intentional exporter
        payload["tables"][table] = rows
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.open(path, "wb", compresslevel=9) as handle:
        handle.write(data)
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "rows": {table: len(payload["tables"][table]) for table in TABLES},
    }


def load_cache(catalog: UnifiedCatalog, path: str | Path, force: bool = False) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return {"loaded": False, "reason": "snapshot missing", "path": str(path)}
    existing = catalog._scalar("SELECT COUNT(*) FROM works")  # noqa: SLF001
    if existing and not force:
        return {"loaded": False, "reason": "cache already populated", "works": existing}
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        payload = json.load(handle)
    tables = payload.get("tables") or {}
    inserted = {table: 0 for table in TABLES}
    for table in TABLES:
        rows = tables.get(table) or []
        if not rows:
            continue
        columns = list(rows[0].keys())
        placeholders = ",".join("?" for _ in columns)
        sql = (
            f"INSERT OR REPLACE INTO {table} ({','.join(columns)}) VALUES ({placeholders})"
        )
        for start in range(0, len(rows), BATCH):
            chunk = rows[start : start + BATCH]
            with catalog.db._lock:  # noqa: SLF001 - shared connection by design
                catalog.db._conn.executemany(sql, [tuple(row[col] for col in columns) for row in chunk])
            inserted[table] += len(chunk)
        with catalog.db._lock:  # noqa: SLF001
            catalog.db._conn.commit()
    catalog.db.set_meta("cache_snapshot_loaded_at", payload.get("generated_at") or "")
    return {"loaded": True, "rows": inserted, "path": str(path)}
