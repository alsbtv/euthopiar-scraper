"""Admin job manager: sync job and health report."""

from __future__ import annotations

from typing import Any

from .config import Settings
from .db import Database, now_iso
from .scanner import Scanner


class JobManager:
    def __init__(self, db: Database, scanner: Scanner, settings: Settings, providers: dict[str, Any] | None = None, turso: Any | None = None):
        self.db = db
        self.scanner = scanner
        self.settings = settings
        self.providers = providers or {}
        self.turso = turso
        self.last_sync_started_at: str | None = None

    async def sync(self, force: bool = False, include_discovery: bool | None = None) -> dict[str, Any]:
        self.last_sync_started_at = now_iso()
        result = await self.scanner.start_scan(force=force, include_discovery=include_discovery)
        result["started_at"] = self.last_sync_started_at
        result["job"] = "sync"
        return result

    def health(self) -> dict[str, Any]:
        latest = self.db.get_latest_scan()
        progress = self.scanner.scan_progress()
        snapshot_meta = {
            "path": str(self.settings.snapshot_path),
            "exists": self.settings.snapshot_path.exists(),
            "generated_at": self.db.get_meta("snapshot_generated_at"),
            "items": self.db.get_meta("snapshot_items"),
        }
        return {
            "status": "ok",
            "time": now_iso(),
            "database": {
                "engine": "turso" if self.settings.turso_enabled else "sqlite-local",
                "items": self.db.count_items(),
                "repos": self.db.count_repos(),
            },
            "snapshot": snapshot_meta,
            "turso": {
                "configured": self.settings.turso_enabled,
                "mode": "source-of-truth" if self.settings.turso_enabled else "local-sqlite-only",
                "last_push_at": self.db.get_meta("last_push_at"),
                "last_error": self.db.get_meta("last_turso_error"),
            },
            "assistant": {"enabled": self.settings.assistant_enabled},
            "images": {
                "enabled": self.settings.images_enabled,
                "worker": self.settings.image_worker_url,
                "render_serves_images": False,
            },
            "scheduler": {
                "mode": "github_actions",
                "workflow": ".github/workflows/schedule.yml",
                "server_cron_enabled": self.settings.background_scan,
                "auto_scan_on_start": self.settings.auto_scan_on_start,
            },
            "providers": sorted(self.providers.keys()),
            "scan_running": self.scanner.is_running(),
            "latest_scan": latest,
            "progress": progress.get("scan", {}).get("progress_percent") if progress.get("scan") else 0.0,
            "last_sync_started_at": self.last_sync_started_at,
        }
