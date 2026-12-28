"""Export the local cache database to app/data/cache_snapshot.json.gz."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.cache_snapshot import export_cache
from app.catalog import UnifiedCatalog
from app.config import Settings
from app.db import Database


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=str(ROOT / "data"))
    parser.add_argument("--out", default=str(ROOT / "app" / "data" / "cache_snapshot.json.gz"))
    args = parser.parse_args()
    settings = Settings(data_dir=Path(args.data_dir), cache_worker_enabled=False)
    db = Database(settings.db_path)
    catalog = UnifiedCatalog(db, fetcher=None, settings=settings)  # type: ignore[arg-type]
    print(export_cache(catalog, args.out))
    print(catalog.status())
    db.close()


if __name__ == "__main__":
    main()
