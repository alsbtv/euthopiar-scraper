"""Scan orchestration: discovery, concurrent fetch/parse, unified JSON export."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from .config import Settings
from .db import Database, now_iso
from .fetch import Fetcher
from .models import FetchResult, ParseOutcome
from .parsers import DIRECTORY_KINDS, ParseError, parse_payload

DISCOVERY_HINT_KINDS = {"stremio_csv", "stremio_catalog", "html_directory", "link_list", "aniyomi_index", "js_repo", "stremio_manifest", "auto"}


def new_scan_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"scan_{stamp}_{uuid.uuid4().hex[:6]}"


class Scanner:
    def __init__(self, db: Database, fetcher: Fetcher, settings: Settings, turso: Any | None = None):
        self.db = db
        self.fetcher = fetcher
        self.settings = settings
        self.turso = turso
        self._task: asyncio.Task[Any] | None = None
        self._current_scan_id: str | None = None

    # -------------------------------------------------------------- seed data

    def load_seed_sources(self) -> list[dict[str, Any]]:
        path = self.settings.sources_path
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(data, dict):
            data = data.get("sources", [])
        return [s for s in data if isinstance(s, dict) and s.get("url")]

    def sync_seed_repos(self) -> int:
        count = 0
        for source in self.load_seed_sources():
            self.db.upsert_repo(
                source["url"],
                kind=source.get("kind", "auto"),
                name=source.get("name"),
                category=source.get("category", "seed"),
                role=source.get("role", "source"),
            )
            count += 1
        return count

    # -------------------------------------------------------------- scanning

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start_scan(self, force: bool = False, include_discovery: bool | None = None) -> dict[str, Any]:
        if self.is_running() and self._current_scan_id:
            return {"scan_id": self._current_scan_id, "status": "running", "already_running": True}
        scan_id = new_scan_id()
        self._current_scan_id = scan_id
        self._task = asyncio.create_task(self._run_safe(scan_id, force, include_discovery))
        # Yield so the scan row exists before the HTTP response is sent.
        await asyncio.sleep(0)
        return {"scan_id": scan_id, "status": "running", "already_running": False}

    async def _run_safe(self, scan_id: str, force: bool, include_discovery: bool | None) -> None:
        try:
            await self.execute_scan(force=force, include_discovery=include_discovery, scan_id=scan_id)
        except asyncio.CancelledError:
            self.db.update_scan(scan_id, status="cancelled", finished_at=now_iso(), error="cancelled")
            raise
        except Exception as exc:  # keep the service alive; record the failure
            self.db.update_scan(
                scan_id, status="failed", finished_at=now_iso(), error=f"{type(exc).__name__}: {exc}"
            )

    async def execute_scan(
        self,
        force: bool = False,
        include_discovery: bool | None = None,
        scan_id: str | None = None,
    ) -> str:
        """Run a full scan synchronously (used by tests and by the background task)."""
        scan_id = scan_id or new_scan_id()
        self._current_scan_id = scan_id
        if not self.db.get_scan(scan_id):
            self.db.create_scan(scan_id)

        discovery = self.settings.discovery_enabled if include_discovery is None else include_discovery
        self.sync_seed_repos()
        now = now_iso()
        repos_ok = repos_failed = repos_proxy = repos_done = 0
        discovered = 0

        try:
            # Phase 1: discovery. Fetch directory-type sources and register derived repos.
            if discovery:
                seeds = [s for s in self.load_seed_sources() if s.get("role") == "discovery"]
                derived: list[tuple[str, str]] = []
                sem = asyncio.Semaphore(self.settings.concurrency)

                async def run_discovery(source: dict[str, Any]) -> tuple[str, FetchResult]:
                    async with sem:
                        result = await self.fetcher.fetch(source["url"], force=force)
                    return source["url"], result

                results = await asyncio.gather(*(run_discovery(s) for s in seeds), return_exceptions=True)
                for entry in results:
                    if isinstance(entry, BaseException):
                        continue
                    src_url, result = entry
                    repo = self.db.get_repo_by_url(src_url)
                    if not result.ok:
                        status = "proxy_required" if result.needs_proxy else "failed"
                        if repo:
                            self.db.update_repo(
                                repo["id"],
                                status=status,
                                error=result.error or f"HTTP {result.status_code}",
                                http_status=result.status_code,
                                last_scanned_at=now_iso(),
                            )
                        continue
                    try:
                        outcome = parse_payload(result.text, src_url, result.content_type)
                    except ParseError as exc:
                        if repo:
                            self.db.update_repo(
                                repo["id"], status="failed", error=f"parse error: {exc}",
                                http_status=result.status_code, last_scanned_at=now_iso(),
                            )
                        continue
                    for url in outcome.derived_urls:
                        derived.append((url, src_url))
                    if repo:
                        self.db.update_repo(
                            repo["id"], status="ok", error=None, kind=outcome.kind,
                            http_status=result.status_code, last_scanned_at=now_iso(),
                        )

                existing = self.db.existing_repo_urls()
                for url, parent in derived:
                    if discovered >= self.settings.max_discovered:
                        break
                    if url in existing:
                        continue
                    category = "stremio" if ("manifest.json" in url or "strem.io" in url) else "discovered"
                    if "index.min.json" in url:
                        category = "aniyomi"
                    self.db.upsert_repo(
                        url,
                        kind="auto",
                        category=category,
                        discovered_from=parent,
                        role="source",
                    )
                    existing.add(url)
                    discovered += 1

            total_repos = self.db.count_repos()
            self.db.update_scan(scan_id, repos_total=total_repos, discovered=discovered, status="running")

            # Phase 2: scan every repo concurrently.
            _, all_repos = self.db.list_repos(limit=max(total_repos, 1) + 10, offset=0)
            pending = list(all_repos)
            if len(all_repos) < total_repos:
                # Safety for very large tables: fetch in pages.
                pending = []
                offset = 0
                while True:
                    _, page = self.db.list_repos(limit=500, offset=offset)
                    if not page:
                        break
                    pending.extend(page)
                    offset += 500

            sem = asyncio.Semaphore(self.settings.concurrency)
            progress_lock = asyncio.Lock()

            async def scan_repo(repo: dict[str, Any]) -> None:
                nonlocal repos_ok, repos_failed, repos_proxy, repos_done
                async with sem:
                    result = await self.fetcher.fetch(repo["url"], force=force)
                    status = "ok"
                    error: str | None = None
                    if not result.ok:
                        status = "proxy_required" if result.needs_proxy else "failed"
                        error = result.error or f"HTTP {result.status_code}"
                        self.db.update_repo(
                            repo["id"],
                            status=status,
                            error=error,
                            http_status=result.status_code,
                            last_scanned_at=now_iso(),
                        )
                    else:
                        try:
                            outcome: ParseOutcome = parse_payload(
                                result.text, repo["url"], result.content_type, repo.get("kind")
                            )
                        except ParseError as exc:
                            status = "failed"
                            error = f"parse error: {exc}"
                            self.db.update_repo(
                                repo["id"],
                                status=status,
                                error=error,
                                http_status=result.status_code,
                                last_scanned_at=now_iso(),
                            )
                        else:
                            if outcome.kind in DIRECTORY_KINDS:
                                self.db.clear_repo_items(repo["id"])
                                self.db.update_repo(
                                    repo["id"],
                                    kind=outcome.kind,
                                    status="ok",
                                    error=None,
                                    item_count=0,
                                    http_status=result.status_code,
                                    last_scanned_at=now_iso(),
                                )
                            else:
                                item_list, _deleted = self.db.replace_repo_items(repo, outcome.items)
                                # Update kind and http status; per-item errors stay in scan error log.
                                repo_meta = self.db.get_repo(repo["id"])
                                kind_value = repo_meta["kind"] if repo_meta else repo["kind"]
                                if outcome.kind and kind_value == "auto":
                                    self.db.update_repo(repo["id"], kind=outcome.kind)
                                self.db.update_repo(
                                    repo["id"],
                                    http_status=result.status_code,
                                    error=None,
                                    last_scanned_at=now_iso(),
                                )
                    async with progress_lock:
                        repos_done += 1
                        items_total = self.db.count_items()
                        self.db.update_scan(
                            scan_id,
                            repos_done=repos_done,
                            repos_ok=repos_ok,
                            repos_failed=repos_failed,
                            repos_proxy=repos_proxy,
                            items_total=items_total,
                        )

                # repo status counters (read back from the repo row for exactness)
                updated = self.db.get_repo(repo["id"])
                async with progress_lock:
                    if updated and updated["status"] == "ok":
                        repos_ok += 1
                    elif updated and updated["status"] == "proxy_required":
                        repos_proxy += 1
                    else:
                        repos_failed += 1

            await asyncio.gather(*(scan_repo(repo) for repo in pending))

            total_items_rows, _ = self.db.list_items(limit=1, offset=0)
            self.db.update_scan(
                scan_id,
                status="completed",
                finished_at=now_iso(),
                repos_total=len(pending),
                repos_done=repos_done,
                repos_ok=repos_ok,
                repos_failed=repos_failed,
                repos_proxy=repos_proxy,
                items_total=total_items_rows,
                discovered=discovered,
            )
            self.export_index()
            if self.turso is not None and getattr(self.turso, "enabled", False):
                try:
                    await self.turso.push(self.db)
                    self.db.set_meta("last_push_at", now_iso())
                except Exception as exc:  # Turso is optional: keep local index working
                    self.db.set_meta("last_turso_error", f"{type(exc).__name__}: {exc}")
        except asyncio.CancelledError:
            self.db.update_scan(
                scan_id, status="cancelled", finished_at=now_iso(), error="cancelled",
                repos_done=repos_done, repos_ok=repos_ok, repos_failed=repos_failed,
                repos_proxy=repos_proxy, discovered=discovered,
            )
            raise
        except Exception as exc:
            self.db.update_scan(
                scan_id, status="failed", finished_at=now_iso(), error=f"{type(exc).__name__}: {exc}",
                repos_done=repos_done, repos_ok=repos_ok, repos_failed=repos_failed,
                repos_proxy=repos_proxy, discovered=discovered,
            )
            raise
        finally:
            if self._current_scan_id == scan_id and (self._task is None or self._task.done()):
                pass
        return scan_id

    def export_index(self) -> str:
        data = self.db.export_data()
        path = self.settings.export_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        return str(path)

    def scan_progress(self) -> dict[str, Any]:
        latest = self.db.get_latest_scan()
        if not latest:
            return {"running": self.is_running(), "scan": None}
        total = latest.get("repos_total") or 0
        done = latest.get("repos_done") or 0
        percent = round((done / total) * 100.0, 1) if total else 0.0
        latest["progress_percent"] = percent
        latest["running"] = self.is_running() and latest.get("status") == "running"
        return {"running": latest["running"], "scan": latest}
