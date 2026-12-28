"""Build the unified catalog cache locally (resumable).

Usage:
    python scripts/cache_build.py --minutes 4 --concurrency 24
    python scripts/cache_build.py --status
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.catalog import UnifiedCatalog
from app.config import Settings
from app.db import Database
from app.fetch import Fetcher
from app.snapshot import load_snapshot_into_db

ROOT = ROOT_DIR


async def _run(args: argparse.Namespace) -> dict:
    settings = Settings(
        data_dir=Path(args.data_dir),
        sources_path=ROOT / "app" / "data" / "sources.json",
        snapshot_path=ROOT / "app" / "data" / "snapshot.json.gz",
        cache_worker_enabled=False,
        cache_concurrency=args.concurrency,
        cache_task_timeout=args.task_timeout,
        cache_meta_budget=args.meta_budget,
        timeout=args.task_timeout,
        max_retries=1,
    )
    db = Database(settings.db_path)
    if db.count_items() == 0:
        print("loading snapshot:", load_snapshot_into_db(db, settings.snapshot_path))
    fetcher = Fetcher(db, settings)
    catalog = UnifiedCatalog(db, fetcher, settings)
    print("seed:", catalog.seed_tasks(force=args.reseed))
    if args.status:
        status = catalog.status()
        print(json.dumps(status, indent=1))
        await fetcher.close()
        db.close()
        return status
    deadline = time.time() + args.minutes * 60
    while time.time() < deadline:
        result = await catalog.run_batch(batch=args.batch)
        print(json.dumps({"batch": result, "status": catalog.status()}))
        if result["processed"] == 0:
            break
    await fetcher.close()
    status = catalog.status()
    db.close()
    return status


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=str(ROOT / "data"))
    parser.add_argument("--minutes", type=float, default=4.0)
    parser.add_argument("--concurrency", type=int, default=24)
    parser.add_argument("--batch", type=int, default=96)
    parser.add_argument("--task-timeout", type=float, default=10.0)
    parser.add_argument("--meta-budget", type=int, default=200)
    parser.add_argument("--reseed", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    status = asyncio.run(_run(args))
    print("FINAL", json.dumps(status))


if __name__ == "__main__":
    main()
