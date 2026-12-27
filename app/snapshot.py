"""Snapshot support: build the local SQLite cache from the bundled snapshot or Turso."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

from .classify import build_coverage, classify_item
from .db import Database, item_id_for
from .models import ParsedItem


def read_snapshot(path: str | Path) -> dict[str, Any] | None:
    path = Path(path)
    if not path.exists():
        return None
    try:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "items" not in data:
        return None
    return data


def _parsed_from_row(row: dict[str, Any]) -> ParsedItem:
    def _json(value: Any, fallback: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except ValueError:
                return fallback
        return value if value is not None else fallback

    return ParsedItem(
        kind=row["kind"],
        addon_id=row["addon_id"],
        name=row["name"],
        description=row.get("description") or "",
        version=row.get("version") or "",
        author=row.get("author") or "",
        logo=row.get("logo") or "",
        homepage=row.get("homepage") or "",
        types=list(_json(row.get("types"), [])),
        catalogs=list(_json(row.get("catalogs"), [])),
        sources=list(_json(row.get("sources"), [])),
        resources=list(_json(row.get("resources"), [])),
        meta=dict(_json(row.get("meta"), {})),
        stream_support=bool(row.get("stream_support")),
        filename=row.get("filename") or "",
        lang=row.get("lang") or "",
        raw=dict(_json(row.get("raw"), {})),
    )


def load_rows_into_db(db: Database, repos: list[dict[str, Any]], items: list[dict[str, Any]]) -> dict[str, Any]:
    """Insert repo/item rows (snapshot or Turso) into the local SQLite cache."""
    by_repo: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        by_repo.setdefault(item.get("repo_id") or "", []).append(item)

    loaded_repos = 0
    loaded_items = 0
    for repo in repos:
        rid = db.upsert_repo(
            repo["url"],
            kind=repo.get("kind") or "auto",
            name=repo.get("name"),
            category=repo.get("category"),
            discovered_from=repo.get("discovered_from"),
            role=repo.get("role") or "source",
        )
        row_repo = db.get_repo(rid)
        repo_items = by_repo.get(repo.get("id") or "", [])
        if repo_items:
            parsed = [_parsed_from_row(r) for r in repo_items]
            count, _ = db.replace_repo_items(row_repo, parsed, status="ok", error=None)
            for item_row, parsed_item in zip(repo_items, parsed):
                result = classify_item(
                    {
                        "kind": parsed_item.kind,
                        "addon_id": parsed_item.addon_id,
                        "name": parsed_item.name,
                        "filename": parsed_item.filename,
                        "description": parsed_item.description,
                        "meta": parsed_item.meta,
                        "status": item_row.get("status") or "ok",
                    },
                    repo,
                )
                db.set_item_classification(
                    item_id_for(parsed_item.kind, repo["url"], parsed_item.addon_id),
                    result["classification"],
                )
            loaded_items += count
        db.update_repo(
            rid,
            kind=repo.get("kind") or row_repo["kind"],
            status=repo.get("status") or "pending",
            error=repo.get("error"),
            http_status=repo.get("http_status"),
            item_count=len(repo_items),
            last_scanned_at=repo.get("last_scanned_at"),
        )
        loaded_repos += 1
    return {"loaded": True, "repos": loaded_repos, "items": loaded_items}


def load_snapshot_into_db(db: Database, path: str | Path, force: bool = False) -> dict[str, Any]:
    """Populate the local SQLite cache from a snapshot when the cache is empty."""
    if db.count_items() > 0 and not force:
        return {"loaded": False, "reason": "database already has items", "items": db.count_items()}
    data = read_snapshot(path)
    if not data:
        return {"loaded": False, "reason": "snapshot not found or invalid", "items": 0}
    result = load_rows_into_db(db, data.get("repos") or [], data.get("items") or [])
    db.set_meta("snapshot_generated_at", str(data.get("generated_at") or ""))
    db.set_meta("snapshot_items", str(len(data.get("items") or [])))
    return result


def write_snapshot(db: Database, path: str | Path) -> str:
    """Write the current index as a gzip snapshot (used by the scheduled job)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = db.export_data()
    snapshot = {
        "generated_at": data["generated_at"],
        "repos": data["repos"],
        "items": data["items"],
    }
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=9) as handle:
        json.dump(snapshot, handle, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)
    return str(path)


def coverage_from_db(db: Database, probes: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    data = db.export_data()
    return build_coverage(data["items"], data["repos"], probes)
