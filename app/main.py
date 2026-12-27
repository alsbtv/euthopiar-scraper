"""FastAPI application for euthopiar-scraper."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .config import Settings
from .db import Database, now_iso
from .fetch import Fetcher
from .scanner import Scanner


class ScanRequest(BaseModel):
    force: bool = Field(default=False, description="Ignore cached responses and fetch fresh copies")
    include_discovery: bool | None = Field(
        default=None, description="Override DISCOVERY_ENABLED for this scan"
    )


def create_app(
    settings: Settings | None = None,
    fetcher: Fetcher | None = None,
    scanner: Scanner | None = None,
) -> FastAPI:
    settings = settings or Settings()
    db = Database(settings.db_path)
    fetcher = fetcher or Fetcher(db, settings)
    scanner = scanner or Scanner(db, fetcher, settings)

    async def _periodic_scan() -> None:
        while True:
            await asyncio.sleep(max(60, settings.scan_interval))
            try:
                await scanner.start_scan()
            except Exception:
                continue

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = db
        app.state.fetcher = fetcher
        app.state.scanner = scanner
        app.state.settings = settings

        # Mark scans left "running" by a previous process as failed.
        latest = db.get_latest_scan()
        if latest and latest.get("status") == "running":
            db.update_scan(
                latest["id"], status="failed", finished_at=now_iso(),
                error="interrupted by service restart",
            )

        scanner.sync_seed_repos()
        tasks: list[asyncio.Task[Any]] = []
        if settings.background_scan:
            tasks.append(asyncio.create_task(_periodic_scan()))
        if settings.auto_scan_on_start:
            tasks.append(asyncio.create_task(scanner.start_scan()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            if scanner._task and not scanner._task.done():
                scanner._task.cancel()
                try:
                    await scanner._task
                except (asyncio.CancelledError, Exception):
                    pass
            await fetcher.close()
            db.close()

    app = FastAPI(
        title="Euthopiar Scraper",
        version=__version__,
        description=(
            "Unified index of Stremio/Nuvio addons, Nuvio/Euthopiar JS plugins, "
            "Aniyomi extensions and link extractors, with SQLite + FTS5 search."
        ),
        lifespan=lifespan,
    )

    @app.get("/", include_in_schema=False)
    def root() -> dict[str, Any]:
        return {
            "name": "euthopiar-scraper",
            "version": __version__,
            "docs": "/docs",
            "endpoints": [
                "/health", "/stats", "/addons", "/addons/{id}", "/search",
                "/scan", "/scan/status", "/repos", "/export",
            ],
        }

    @app.get("/health")
    def health(request: Request) -> dict[str, Any]:
        db_ok = True
        try:
            db.count_repos()
        except Exception:
            db_ok = False
        return {
            "status": "ok" if db_ok else "degraded",
            "service": "euthopiar-scraper",
            "version": __version__,
            "time": now_iso(),
            "database": db_ok,
            "scan_running": scanner.is_running(),
        }

    @app.get("/stats")
    def stats() -> dict[str, Any]:
        data = db.stats()
        data["scan_running"] = scanner.is_running()
        data["progress_percent"] = scanner.scan_progress()["scan"].get("progress_percent", 0.0) if data.get("latest_scan") else 0.0
        return data

    @app.get("/addons")
    def addons(
        kind: str | None = Query(default=None, description="stremio | js_scraper | aniyomi | extractor"),
        status: str | None = Query(default=None, description="ok | failed | proxy_required"),
        repo: str | None = Query(default=None, description="Exact repository URL"),
        q: str | None = Query(default=None, description="Substring filter on name/description/id"),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        include_raw: bool = Query(default=False),
    ) -> dict[str, Any]:
        total, items = db.list_items(
            kind=kind, status=status, repo_url=repo, q=q, limit=limit, offset=offset,
            include_raw=include_raw,
        )
        return {"total": total, "limit": limit, "offset": offset, "items": items}

    @app.get("/addons/{item_id}")
    def addon_detail(item_id: str) -> dict[str, Any]:
        item = db.get_item(item_id)
        if not item:
            raise HTTPException(status_code=404, detail="Addon not found")
        return item

    @app.get("/search")
    def search(
        q: str = Query(..., min_length=1, max_length=200),
        kind: str | None = Query(default=None),
        status: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        total, items = db.search(q=q, limit=limit, offset=offset, kind=kind, status=status)
        return {"query": q, "total": total, "limit": limit, "offset": offset, "items": items}

    @app.post("/scan", status_code=202)
    async def start_scan(payload: ScanRequest | None = None) -> JSONResponse:
        payload = payload or ScanRequest()
        result = await scanner.start_scan(
            force=payload.force, include_discovery=payload.include_discovery
        )
        return JSONResponse(status_code=202, content=result)

    @app.get("/scan/status")
    def scan_status(scan_id: str | None = Query(default=None)) -> dict[str, Any]:
        if scan_id:
            scan = db.get_scan(scan_id)
            if not scan:
                raise HTTPException(status_code=404, detail="Scan not found")
            total = scan.get("repos_total") or 0
            done = scan.get("repos_done") or 0
            scan["progress_percent"] = round((done / total) * 100.0, 1) if total else 0.0
            return {"running": scanner.is_running() and scan.get("status") == "running", "scan": scan}
        return scanner.scan_progress()

    @app.get("/repos")
    def repos(
        status: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        role: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        total, rows = db.list_repos(status=status, kind=kind, role=role, limit=limit, offset=offset)
        return {"total": total, "limit": limit, "offset": offset, "repos": rows}

    @app.get("/export")
    def export() -> dict[str, Any]:
        return db.export_data()

    return app


app = create_app()
