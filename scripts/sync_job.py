"""Scheduled sync job for GitHub Actions (server cron stays disabled).

Builds the local cache from the bundled snapshot, runs a full scan, mirrors to
Turso when configured, and writes the updated snapshot + coverage report.

Usage: python scripts/sync_job.py [--force] [--no-snapshot]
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
from app.scanner import Scanner  # noqa: E402
from app.snapshot import load_snapshot_into_db, write_snapshot  # noqa: E402
from app.turso import TursoClient, TursoMirror  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="Ignore the HTTP cache")
    parser.add_argument("--no-snapshot", action="store_true", help="Do not rewrite the snapshot file")
    args = parser.parse_args()

    settings = Settings()
    db = Database(settings.db_path)
    loaded = load_snapshot_into_db(db, settings.snapshot_path)
    print("cache from snapshot:", loaded)

    fetcher = Fetcher(db, settings)
    turso = None
    if settings.turso_enabled:
        turso = TursoMirror(TursoClient(settings.turso_url or "", settings.turso_token or ""))
    scanner = Scanner(db, fetcher, settings, turso=turso)

    scan_id = await scanner.execute_scan(force=args.force)
    scan = db.get_scan(scan_id) or {}
    print(
        "scan:", scan_id, scan.get("status"),
        "repos:", scan.get("repos_done"), "/", scan.get("repos_total"),
        "ok:", scan.get("repos_ok"), "failed:", scan.get("repos_failed"), "proxy:", scan.get("repos_proxy"),
        "items:", scan.get("items_total"),
    )

    if not args.no_snapshot:
        path = write_snapshot(db, settings.snapshot_path)
        print("snapshot written:", path)

    data = db.export_data()
    report = build_coverage(data["items"], data["repos"])
    coverage_path = Path(__file__).resolve().parents[1] / "coverage.json"
    coverage_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("coverage:", report["by_classification"], "unclassified:", report["unclassified"])

    await fetcher.close()
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
