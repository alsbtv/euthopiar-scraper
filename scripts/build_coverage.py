"""Build coverage.json: classification + status + reason for every indexed item.

By default the local SQLite cache is built from the bundled snapshot
(app/data/snapshot.json.gz). With --probe, a lightweight liveness probe runs on
Stremio manifests and JS script URLs so dead addons are detected.

Usage: python scripts/build_coverage.py [--out coverage.json] [--probe] [--db path]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.classify import build_coverage  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.fetch import Fetcher  # noqa: E402
from app.snapshot import load_snapshot_into_db  # noqa: E402


async def probe_items(db: Database, fetcher: Fetcher, items: list[dict], concurrency: int = 30) -> dict[str, dict]:
    targets = []
    for item in items:
        if item["kind"] == "stremio" and item.get("homepage"):
            targets.append((item["id"], item["homepage"]))
        elif item["kind"] in ("js_scraper", "extractor") and item.get("filename", "").startswith("http"):
            targets.append((item["id"], item["filename"]))
    sem = asyncio.Semaphore(concurrency)
    probes: dict[str, dict] = {}

    async def run(item_id: str, url: str) -> None:
        async with sem:
            result = await fetcher.fetch(url)
        if result.ok:
            probes[item_id] = {"ok": True, "status_code": result.status_code, "url": url}
        else:
            probes[item_id] = {
                "ok": False,
                "status_code": result.status_code,
                "reason": result.error or f"HTTP {result.status_code}",
                "url": url,
            }

    await asyncio.gather(*(run(i, u) for i, u in targets))
    return probes


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="coverage.json")
    parser.add_argument("--db", default="")
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()

    settings = Settings()
    settings.providers_enabled = False
    db = Database(args.db or str(settings.db_path))
    load_snapshot_into_db(db, settings.snapshot_path)
    data = db.export_data()
    probes: dict[str, dict] = {}
    if args.probe:
        fetcher = Fetcher(db, settings)
        probes = await probe_items(db, fetcher, data["items"])
        await fetcher.close()
        db.set_meta("coverage_probed_at", "set")
    report = build_coverage(data["items"], data["repos"], probes)
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("total:", report["total"], "classified:", report["classified"], "unclassified:", report["unclassified"])
    print("by_classification:", report["by_classification"])
    print("by_status:", report["by_status"])
    print("by_execution:", report["by_execution"])
    print("by_kind:", report["by_kind"])
    if probes:
        dead = [p for p in probes.values() if not p.get("ok")]
        print("probed:", len(probes), "failed probes:", len(dead))
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
