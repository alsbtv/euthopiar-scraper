"""FastAPI application for euthopiar-scraper."""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .assistant import AssistantService, ServiceDisabled
from .browser import BrowserService
from .cache_snapshot import export_cache, load_cache
from .remote_snapshot import download_snapshot, upload_snapshot
from .catalog import UnifiedCatalog
from .config import Settings
from .db import Database, now_iso
from .fetch import Fetcher
from .images import ImageSigner
from .news import NewsService
from .vision import ImageSearch
from .jobs import JobManager
from .localize import has_arabic
from .metadata import MetadataService
from .normalize import normalize_title
from .providers.base import ProviderBlocked, ProviderError
from .providers.registry import PROVIDER_NAMES, build_providers
from .resolver import RESOLVE_HARD_TIMEOUT, Resolver
from .scanner import Scanner
from .schedule import ScheduleService
from .snapshot import load_snapshot_into_db
from .translate import TranslateService
from .turso import TursoClient, TursoMirror

from .schemas import (
    AddonsResponse,
    AdminSyncRequest,
    AdminSyncResponse,
    AssistantRequest,
    AssistantResponse,
    HealthResponse,
    HomeResponse,
    ResolveRequest,
    ResolveResponse,
    ScanRequest,
    ScanStartResponse,
    ScheduleResponse,
    SearchResponse,
    StatsResponse,
    SubtitlesResponse,
    TitleDetail,
)


def create_app(
    settings: Settings | None = None,
    fetcher: Fetcher | None = None,
    scanner: Scanner | None = None,
    providers: dict[str, Any] | None = None,
    assistant: AssistantService | None = None,
    schedule_service: ScheduleService | None = None,
    resolver: Resolver | None = None,
    turso: TursoMirror | None = None,
    catalog: UnifiedCatalog | None = None,
    translate_service: TranslateService | None = None,
) -> FastAPI:
    settings = settings or Settings()
    db = Database(settings.db_path)
    fetcher = fetcher or Fetcher(db, settings)

    if turso is None and settings.turso_enabled:
        turso = TursoMirror(TursoClient(settings.turso_url or "", settings.turso_token or ""))
    if scanner is None:
        scanner = Scanner(db, fetcher, settings, turso=turso)
    elif scanner.turso is None and turso is not None:
        scanner.turso = turso

    if providers is None:
        providers = build_providers() if settings.providers_enabled else {}
    signer = ImageSigner(settings)
    metadata = MetadataService(settings, db=db)
    translate_service = translate_service or TranslateService(settings, db=db)
    resolver = resolver or Resolver(providers=providers, db=db, ttl=settings.resolver_ttl)
    assistant = assistant or AssistantService(settings, db=db, providers=providers, metadata=metadata)
    browser = BrowserService(settings)
    image_search_service = ImageSearch()
    news_service = NewsService(translate_service)
    schedule_service = schedule_service or ScheduleService(settings, providers=providers)
    jobs = JobManager(db, scanner, settings, providers=providers, turso=turso)
    catalog = catalog or UnifiedCatalog(db, fetcher, settings)

    async def _periodic_scan() -> None:
        # Disabled by default: scheduling runs in GitHub Actions.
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
        app.state.providers = providers
        app.state.resolver = resolver
        app.state.jobs = jobs
        app.state.metadata = metadata
        app.state.translate = translate_service
        app.state.catalog = catalog
        app.state.browser = browser

        latest = db.get_latest_scan()
        if latest and latest.get("status") == "running":
            db.update_scan(
                latest["id"], status="failed", finished_at=now_iso(),
                error="interrupted by service restart",
            )

        # Catalogue hydration is heavy (downloads and parses a ~70 MB snapshot).
        # It must never block the event loop, or the platform sees no open port
        # and kills the deploy during the port scan. Load it in the background.
        startup: dict[str, Any] = {"turso": None, "snapshot": None, "phase": "loading"}
        app.state.startup = startup

        def _load_catalogue() -> None:
            try:
                startup["snapshot"] = load_snapshot_into_db(db, settings.snapshot_path)
                try:
                    scanner.sync_seed_repos()
                except Exception:
                    pass
                try:
                    db.purge_embed_resolver_cache()
                except Exception:
                    pass
                try:
                    with db._lock:
                        db._conn.execute("DELETE FROM resolver_cache")
                        db._conn.commit()
                except Exception:
                    pass
                # The freshest snapshot lives on the release asset; prefer it over
                # the copy that ships in the repo, so a restart never rolls back.
                downloaded: dict[str, Any] | None = None
                if settings.cache_snapshot_url:
                    try:
                        downloaded = download_snapshot(settings.cache_snapshot_url, settings.cache_snapshot_path)
                        startup["cache_snapshot_download"] = downloaded
                    except Exception as exc:  # pragma: no cover - defensive
                        downloaded = None
                        startup["cache_snapshot_download"] = {"downloaded": False, "error": f"{type(exc).__name__}: {exc}"}
                try:
                    startup["cache_snapshot"] = load_cache(
                        catalog,
                        settings.cache_snapshot_path,
                        force=bool(downloaded and downloaded.get("downloaded")),
                    )
                except Exception as exc:  # pragma: no cover - defensive
                    startup["cache_snapshot"] = {"loaded": False, "error": f"{type(exc).__name__}: {exc}"}
                try:
                    startup["purged"] = catalog.purge_excluded()
                    if (startup["purged"] or {}).get("purged"):
                        db.set_meta("cache_autosave_dirty", "1")
                    startup["media_types"] = catalog.normalize_media_types()
                    startup["localized"] = catalog.backfill_localization()
                except Exception as exc:  # pragma: no cover - defensive
                    startup["normalize"] = {"error": f"{type(exc).__name__}: {exc}"}
                try:
                    startup["catalog_seed"] = catalog.seed_tasks()
                except Exception as exc:  # pragma: no cover - defensive
                    startup["catalog_seed"] = {"error": f"{type(exc).__name__}: {exc}"}
                startup["phase"] = "ready"
                if settings.cache_worker_enabled:
                    catalog.kick()
            except Exception as exc:  # pragma: no cover - defensive
                startup["phase"] = "error"
                startup["error"] = f"{type(exc).__name__}: {exc}"

        async def _hydrate() -> None:
            startup["phase"] = "turso"
            if turso is not None and turso.enabled:
                try:
                    startup["turso"] = await turso.hydrate(db)
                except Exception as exc:
                    startup["turso"] = {"enabled": True, "hydrated": False, "error": f"{type(exc).__name__}: {exc}"}
            await asyncio.to_thread(_load_catalogue)

        tasks: list[asyncio.Task[Any]] = [asyncio.create_task(_hydrate())]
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
            await catalog.stop()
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
            "Unified index of Stremio/Nuvio addons, Nuvio/Euthopiar JS plugins, Aniyomi Kotlin "
            "extensions and link extractors, plus content endpoints backed by three production "
            "sources (Anikoto, AnimeGG, Akwam). Every indexed addon is classified as "
            "js / kotlin / extractor / dead."
        ),
        lifespan=lifespan,
    )

    # ------------------------------------------------------------ admin auth

    def require_admin(request: Request) -> None:
        if not settings.admin_api_key:
            raise HTTPException(status_code=503, detail="admin API disabled: ADMIN_API_KEY is not set")
        supplied = request.headers.get("x-admin-key") or ""
        if not supplied:
            auth = request.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, settings.admin_api_key):
            raise HTTPException(status_code=401, detail="invalid admin key")

    # -------------------------------------------------------------- helpers

    async def _provider_call(coro: Any) -> Any:
        return await asyncio.wait_for(coro, timeout=settings.provider_timeout + 5)

    async def _localize_rows(rows: list[dict[str, Any]], budget: float = 4.0, limit: int = 10) -> list[dict[str, Any]]:
        """Best-effort Arabic title/overview for the returned works (bounded)."""
        if not settings.translate_enabled:
            return rows
        pending = [
            row
            for row in rows
            if row.get("work_id") and (not row.get("title_ar") or (row.get("description") and not row.get("overview_ar")))
        ][:limit]
        if not pending:
            return rows

        async def _one(row: dict[str, Any]) -> None:
            title_ar = row.get("title_ar") or ""
            overview_ar = row.get("overview_ar") or ""
            if not title_ar and row.get("title"):
                try:
                    result = await translate_service.translate(str(row["title"]))
                    value = str(result.get("text") or result.get("translation") or "").strip()
                    if value and has_arabic(value):
                        title_ar = value
                        row["title_ar"] = value
                except Exception:
                    pass
            if not overview_ar and row.get("description"):
                try:
                    result = await translate_service.translate(str(row["description"])[:600])
                    value = str(result.get("text") or result.get("translation") or "").strip()
                    if value and has_arabic(value):
                        overview_ar = value
                        row["overview_ar"] = value
                except Exception:
                    pass
            catalog.update_work_arabic(str(row.get("work_id") or ""), title_ar, overview_ar)

        try:
            await asyncio.wait_for(
                asyncio.gather(*(_one(row) for row in pending), return_exceptions=True), timeout=budget
            )
        except Exception:
            pass
        return rows

    def _sign_cards(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for card in cards:
            if card.get("poster"):
                card["poster"] = signer.sign(card["poster"])
        return cards

    # ------------------------------------------------------------------ meta

    @app.get("/", include_in_schema=False)
    def root() -> dict[str, Any]:
        return {
            "name": "euthopiar-scraper",
            "version": __version__,
            "docs": "/docs",
            "openapi": "/openapi.json",
            "endpoints": [
                "/health", "/stats", "/addons", "/addons/{id}", "/search",
                "/home", "/title/{id}", "/resolve", "/subtitles", "/schedule",
                "/assistant/chat", "/translate", "/bootstrap", "/cache/status",
                "/works", "/works/{id}/episodes", "/scan", "/scan/status", "/repos",
                "/export", "/admin/jobs/sync", "/admin/jobs/health", "/admin/jobs/cache/export",
            ],
        }

    @app.get("/health", response_model=HealthResponse)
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

    @app.get("/stats", response_model=StatsResponse)
    def stats() -> dict[str, Any]:
        data = db.stats()
        data["scan_running"] = scanner.is_running()
        data["classifications"] = db.classification_counts()
        progress = scanner.scan_progress()
        data["progress_percent"] = progress["scan"].get("progress_percent", 0.0) if progress.get("scan") else 0.0
        return data

    # -------------------------------------------------------------- registry

    # ------------------------------------------------------ unified catalog

    def _wake_catalog() -> None:
        if settings.cache_worker_enabled:
            catalog.kick()

    @app.get("/bootstrap")
    async def bootstrap(
        limit: int = Query(default=20, ge=1, le=50),
        q: str | None = Query(default=None, max_length=200),
    ) -> dict[str, Any]:
        """Fast answer from the cache while the queue keeps filling in the background."""
        _wake_catalog()
        status = catalog.status()
        sections = catalog.bootstrap_sections(limit=limit)
        if settings.translate_enabled:
            for section in sections:
                await _localize_rows(section["items"], budget=1.2, limit=4)
        result: dict[str, Any] = {
            "sections": sections,
            "cache": status,
            "warming": status["works_total"] == 0,
            "generated_at": now_iso(),
        }
        # Warm the resolver cache for the works shown on the home screen.
        warm_requests: list[dict[str, Any]] = []
        seen_warm: set[tuple[str, str]] = set()
        for section in sections:
            for card in (section.get("items") or [])[:2]:
                title = str(card.get("title") or "").strip()
                if not title:
                    continue
                media_type = str(card.get("type") or "movie").strip().lower()
                key = (title.lower(), media_type)
                if key in seen_warm:
                    continue
                seen_warm.add(key)
                req: dict[str, Any] = {"title": title, "type": media_type}
                if media_type in ("series", "anime", "tv"):
                    req["season"] = 1
                    req["episode"] = 1
                warm_requests.append(req)
        if warm_requests:
            resolver.prewarm(warm_requests)
        if q:
            result["search"] = catalog.list_works(q=q, limit=limit)
        return result

    @app.get("/cache/status")
    def cache_status() -> dict[str, Any]:
        _wake_catalog()
        return catalog.status()

    @app.get("/works")
    async def works(
        q: str | None = Query(default=None, max_length=200),
        query: str | None = Query(default=None, max_length=200),
        media_type: str | None = Query(default=None, max_length=20),
        year: int | None = Query(default=None, ge=1900, le=2100),
        year_min: int | None = Query(default=None, ge=1900, le=2100),
        year_max: int | None = Query(default=None, ge=1900, le=2100),
        genre: str | None = Query(default=None, max_length=60),
        min_rating: float | None = Query(default=None, ge=0, le=10),
        sort: str | None = Query(default=None, max_length=20, description="rating | year | newest"),
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        _wake_catalog()
        q = q or query
        result = catalog.list_works(
            q=q,
            media_type=media_type,
            limit=limit,
            offset=offset,
            year=year,
            year_min=year_min,
            year_max=year_max,
            genre=genre,
            min_rating=min_rating,
            sort=sort,
        )
        await _localize_rows(result["works"], budget=4.0, limit=10)
        return result

    @app.get("/works/{work_id}/episodes")
    def work_episodes(
        work_id: str,
        limit: int = Query(default=500, ge=1, le=2000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        excluded = catalog._scalar(  # noqa: SLF001 - simple guard
            "SELECT 1 FROM works WHERE work_id = ? AND media_type IN "
            "('sports','sport','channel','live','jav','porn','audiobook','other')",
            (work_id,),
        )
        if excluded:
            return {"work_id": work_id, "episodes": [], "count": 0}
        # The app calls this when a work's page opens: warm the stream cache now so
        # the play button hits a hot cache instead of scraping on demand.
        try:
            rows = catalog._rows("SELECT title, media_type FROM works WHERE work_id = ?", (work_id,))
            if rows:
                row = rows[0]
                title = str(row.get("title") or "").strip()
                media_type = str(row.get("media_type") or "movie").strip().lower()
                keep_out = {"channel", "live", "sports", "sport", "jav", "porn", "audiobook", "other"}
                if title and media_type not in keep_out:
                    warm: dict[str, Any] = {"title": title, "type": media_type}
                    if media_type in ("series", "anime", "tv"):
                        warm["season"] = 1
                        warm["episode"] = 1
                    resolver.prewarm([warm])
        except Exception:
            pass
        every_episode = catalog.episodes_for(work_id, limit=5000, offset=0)
        return {
            "work_id": work_id,
            "episodes": every_episode[int(offset) : int(offset) + int(limit)],
            "count": len(every_episode),
        }

    @app.get("/translate")
    async def translate_get(
        text: str | None = Query(default=None, max_length=4000),
        q: str | None = Query(default=None, max_length=4000),
        to: str = Query(default="ar", max_length=8),
    ) -> dict[str, Any]:
        value = (text or q or "").strip()
        if not value:
            raise HTTPException(status_code=422, detail="provide 'text' or 'q'")
        return await translate_service.translate(value, target=to)

    @app.post("/translate")
    async def translate_post(payload: dict[str, Any]) -> dict[str, Any]:
        value = str(payload.get("text") or payload.get("q") or payload.get("message") or "").strip()
        if not value:
            raise HTTPException(status_code=422, detail="provide 'text' or 'q'")
        target = str(payload.get("to") or payload.get("target") or "ar")
        return await translate_service.translate(value, target=target)

    @app.post("/translate/batch")
    async def translate_batch(payload: dict[str, Any]) -> dict[str, Any]:
        raw = payload.get("lines") or payload.get("texts") or payload.get("items") or []
        if isinstance(raw, str):
            raw = raw.splitlines()
        if not isinstance(raw, list):
            raise HTTPException(status_code=422, detail="provide 'lines' as a list of strings")
        lines = [str(item or "") for item in raw][:300]
        target = str(payload.get("to") or payload.get("target") or "ar")
        try:
            concurrency = int(payload.get("concurrency") or 6)
        except (TypeError, ValueError):
            concurrency = 6
        items = await translate_service.translate_batch(lines, target=target, concurrency=concurrency)
        return {
            "lines": [item["translation"] for item in items],
            "items": items,
            "count": len(items),
            "to": target,
        }

    @app.post("/admin/jobs/cache/export", dependencies=[Depends(require_admin)])
    async def cache_export(upload: bool = Query(default=True)) -> dict[str, Any]:
        if getattr(app.state, "cache_export_running", False):
            return {"started": False, "running": True}
        app.state.cache_export_running = True

        async def _run_export() -> None:
            tmp_path = settings.cache_snapshot_path.with_suffix(".export.json.gz")
            # Pause the crawl while exporting so memory stays low on a small instance.
            catalog.paused = True
            try:
                await asyncio.sleep(1.0)
                exported = await asyncio.to_thread(export_cache, catalog, tmp_path)
                result: dict[str, Any] = {"export": exported}
                if upload:
                    result["remote"] = await asyncio.to_thread(
                        upload_snapshot, tmp_path, name=settings.cache_snapshot_path.name
                    )
                result["finished_at"] = now_iso()
                db.set_meta("cache_export_status", json.dumps(result))
            except Exception as exc:  # pragma: no cover - defensive
                db.set_meta("cache_export_status", json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
            finally:
                catalog.paused = False
                app.state.cache_export_running = False

        asyncio.create_task(_run_export())
        return {"started": True, "running": True}

    @app.get("/admin/jobs/cache/export", dependencies=[Depends(require_admin)])
    async def cache_export_status() -> dict[str, Any]:
        raw = db.get_meta("cache_export_status") or "{}"
        try:
            status = json.loads(raw)
        except (TypeError, ValueError):
            status = {"raw": raw}
        return {"running": bool(getattr(app.state, "cache_export_running", False)), "status": status}

    @app.post("/admin/jobs/cache", dependencies=[Depends(require_admin)])
    async def cache_job(
        seed: bool = Query(default=True),
        batch: int = Query(default=64, ge=1, le=500),
    ) -> dict[str, Any]:
        seeded = catalog.seed_tasks(force=False) if seed else None
        _wake_catalog()
        ran = await catalog.run_batch(batch=batch)
        return {"seeded": seeded, "batch": ran, "status": catalog.status()}

    @app.get("/addons", response_model=AddonsResponse)
    def addons(
        kind: str | None = Query(default=None, description="stremio | js_scraper | aniyomi | extractor"),
        status: str | None = Query(default=None, description="ok | failed | proxy_required"),
        classification: str | None = Query(default=None, description="js | kotlin | extractor | dead"),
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
        if classification:
            items = [i for i in items if i.get("classification") == classification]
            total = len(items)
        for item in items:
            if item.get("logo"):
                item["logo"] = signer.sign(item["logo"])
        return {"total": total, "limit": limit, "offset": offset, "items": items}

    @app.get("/addons/{item_id}")
    def addon_detail(item_id: str) -> dict[str, Any]:
        item = db.get_item(item_id)
        if not item:
            raise HTTPException(status_code=404, detail="Addon not found")
        if item.get("logo"):
            item["logo"] = signer.sign(item["logo"])
        return item

    # ------------------------------------------------------- content contract

    @app.get("/home", response_model=HomeResponse)
    async def home(
        provider_list: str | None = Query(default=None, alias="providers", description="Comma-separated provider keys"),
        limit: int = Query(default=12, ge=1, le=50),
    ) -> dict[str, Any]:
        _wake_catalog()
        requested = [p.strip().lower() for p in provider_list.split(",")] if provider_list else list(providers_order(provider_list))
        selected = [name for name in requested if name in providers]
        statuses: dict[str, dict[str, Any]] = {}
        popular: list[dict[str, Any]] = []
        latest: list[dict[str, Any]] = []

        async def _run(name: str, kind: str) -> list[dict[str, Any]]:
            provider = providers[name]
            try:
                coro = provider.popular(limit=limit) if kind == "popular" else provider.latest(limit=limit)
                rows = await _provider_call(coro)
                statuses.setdefault(name, {"provider": name, "ok": True, "count": len(rows), "error": None})
                return list(rows or [])
            except Exception as exc:
                entry = statuses.setdefault(name, {"provider": name, "ok": False, "count": 0, "error": None})
                entry["ok"] = entry["ok"] and False
                if not entry.get("error"):
                    entry["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                return []

        tasks = []
        for name in selected:
            tasks.append(("popular", name, asyncio.create_task(_run(name, "popular"))))
            tasks.append(("latest", name, asyncio.create_task(_run(name, "latest"))))
        for kind, name, task in tasks:
            rows = await task
            target = popular if kind == "popular" else latest
            for row in rows:
                row = dict(row)
                row["section"] = kind
                target.append(row)

        # De-duplicate by id, keep order.
        def _dedupe(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            seen: set[str] = set()
            out = []
            for row in rows:
                if row["id"] in seen:
                    continue
                seen.add(row["id"])
                out.append(row)
            return out[: max(limit, 20)]

        popular = _sign_cards(_dedupe(popular))
        latest = _sign_cards(_dedupe(latest))
        sections = [
            {"id": "popular", "title": "الأكثر مشاهدة", "items": popular},
            {"id": "latest", "title": "أحدث الإضافات", "items": latest},
        ]

        # Registry section from the classified addon index.
        _, registry_items = db.list_items(limit=limit, offset=0)
        registry_cards = [
            {
                "id": f"index:{item['id']}",
                "source": "index",
                "source_name": "فهرس الإضافات",
                "title": item["name"],
                "poster": signer.sign(item.get("logo") or None),
                "description": item.get("description") or "",
                "type": item.get("kind") or "addon",
                "url": f"/addons/{item['id']}",
                "lang": item.get("lang") or "",
                "classification": item.get("classification") or "",
            }
            for item in registry_items
        ]
        sections.append({"id": "index", "title": "من فهرس الإضافات", "items": registry_cards})
        return {
            "sections": sections,
            "providers_status": [statuses[name] for name in selected],
            "generated_at": now_iso(),
        }

    def providers_order(raw: str | None) -> list[str]:
        order = list(PROVIDER_NAMES)
        if raw:
            chosen = [p.strip().lower() for p in raw.split(",") if p.strip()]
            for name in chosen:
                if name in providers and name not in order:
                    order.append(name)
        return [name for name in order if name in providers]

    @app.get("/title/{title_id:path}", response_model=TitleDetail)
    async def title_detail(title_id: str) -> dict[str, Any]:
        key, _, ref = title_id.partition(":")
        if not ref or key not in providers:
            raise HTTPException(status_code=404, detail=f"unknown title source: {key or title_id}")
        provider = providers[key]
        try:
            details, episodes = await asyncio.gather(
                _provider_call(provider.details(ref)),
                _provider_call(provider.episodes(ref)),
            )
        except ProviderBlocked as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail=f"{key}: provider timed out")
        details = dict(details)
        details["poster"] = signer.sign(details.get("poster") or None)
        details["episodes"] = episodes
        details.setdefault("title_ar", "")
        details.setdefault("overview_ar", "")
        details.setdefault("score", None)
        try:
            meta = await asyncio.wait_for(
                metadata.enrich(details.get("title") or "", source_title=details.get("title") or "", translate=True),
                timeout=14,
            )
            if meta.get("title_ar"):
                details["title_ar"] = meta["title_ar"]
            if meta.get("overview_ar"):
                details["overview_ar"] = meta["overview_ar"]
            if meta.get("score") is not None:
                details["score"] = meta["score"]
        except Exception:
            pass
        return details

    @app.get("/search", response_model=SearchResponse)
    async def search(
        q: str | None = Query(default=None, min_length=1, max_length=200),
        query: str | None = Query(default=None, min_length=1, max_length=200),
        kind: str | None = Query(default=None, description="Registry filter for indexed addons"),
        status: str | None = Query(default=None, description="Registry filter for indexed addons"),
        providers_filter: str | None = Query(default=None, alias="providers", description="Comma-separated sources"),
        include_index: bool = Query(default=True, description="Also search the indexed addon registry"),
        local: bool = Query(default=True, description="Local cache only, no providers"),
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        _wake_catalog()
        q = q or query
        if not q:
            raise HTTPException(status_code=422, detail="provide 'q' or 'query'")
        if local:
            _search_started = time.monotonic()
            works_result = catalog.list_works(q=q, limit=limit, offset=offset)
            works_rows = works_result.get("works") or []
            works_total = int(works_result.get("total") or 0)
            if works_total < 5:
                seen_ids = {str(r.get("work_id") or "") for r in works_rows}

                def _merge_extra(extra: dict[str, Any]) -> int:
                    added = 0
                    for row in extra.get("works") or []:
                        wid = str(row.get("work_id") or "")
                        if wid and wid not in seen_ids:
                            works_rows.append(row)
                            seen_ids.add(wid)
                            added += 1
                    return added

                # Arabic queries often carry filler words ("أفلام أكشن") the index
                # never stores, and the catalogue is mostly English/Czech otherwise.
                original_q = str(q or "")
                media_hint = None
                if any(k in original_q for k in ("افلام", "أفلام", "فيلم")):
                    media_hint = "movie"
                elif any(k in original_q for k in ("مسلسل",)):
                    media_hint = "series"
                elif any(k in original_q for k in ("انمي", "أنمي")):
                    media_hint = "anime"
                reduced = original_q
                for word in ("أفلام", "فيلم", "افلام", "مسلسلات", "مسلسل", "أنمي", "انمي", "أفضل", "افضل", "حلوة", "حلو", "عن", "لي", "شيء", "شي"):
                    reduced = reduced.replace(word, " ")
                reduced = " ".join(reduced.split())
                if reduced and reduced != original_q:
                    extra = catalog.list_works(q=reduced, media_type=media_hint, limit=limit, offset=offset)
                    works_total += _merge_extra(extra)
                if works_total < 5 and has_arabic(original_q):
                    try:
                        english = await translate_service.to_english(reduced or original_q)
                    except Exception:
                        english = ""
                    if english and not has_arabic(english):
                        extra = catalog.list_works(q=english, media_type=media_hint, limit=limit, offset=offset)
                        works_total += _merge_extra(extra)
            for row in works_rows:
                row.setdefault("title_ar", "")
                row["type"] = str(row.get("media_type") or "movie").strip().lower()
                row.setdefault("id", str(row.get("work_id") or ""))
                row.setdefault("source", "cache")
                row.setdefault("source_name", "الكاتالوج الموحد")
                row.setdefault("poster", row.get("poster") or None)
            total_idx = 0
            index_items: list[dict[str, Any]] = []
            if include_index:
                total_idx, index_items = db.search(q=q, limit=limit, offset=offset, kind=kind, status=status)
                for item in index_items:
                    if item.get("logo"):
                        item["logo"] = signer.sign(item["logo"])
            return {
                "query": q,
                "results": works_rows,
                "results_total": len(works_rows),
                "providers_status": [],
                "total": works_total + total_idx,
                "items": index_items,
                "limit": limit,
                "offset": offset,
                "elapsed_ms": int((time.monotonic() - _search_started) * 1000),
            }
        selected = providers_order(providers_filter)
        statuses: dict[str, dict[str, Any]] = {}
        results: list[dict[str, Any]] = []

        async def _run(name: str) -> list[dict[str, Any]]:
            try:
                rows = await _provider_call(providers[name].search(q, limit=limit))
                statuses[name] = {"provider": name, "ok": True, "count": len(rows), "error": None}
                return list(rows or [])
            except Exception as exc:
                statuses[name] = {"provider": name, "ok": False, "count": 0, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
                return []

        groups = await asyncio.gather(*(_run(name) for name in selected)) if selected else []
        for group in groups:
            results.extend(group)

        # Enrich the top results with AniList/Jikan/Kitsu metadata (Arabic fields + score).
        for row in results:
            row.setdefault("title_ar", "")
            row.setdefault("overview_ar", "")
            row.setdefault("score", None)
            row.setdefault("genres", [])
            media_type = str(row.get("type") or "").strip().lower()
            if media_type in ("tv", "series"):
                row["type"] = "series"
            elif media_type == "movie":
                row["type"] = "movie"
            elif media_type == "anime":
                row["type"] = "anime"
        results = [
            row for row in results
            if str(row.get("type") or "").strip().lower()
            not in ("sports", "sport", "channel", "live", "jav", "porn", "audiobook", "other")
        ]
        semaphore = asyncio.Semaphore(6)

        async def _enrich(row: dict[str, Any]) -> None:
            async with semaphore:
                try:
                    meta = await asyncio.wait_for(
                        metadata.enrich(row.get("title") or "", source_title=row.get("title") or "", translate=True),
                        timeout=14,
                    )
                except Exception:
                    return
            if meta.get("title_ar"):
                row["title_ar"] = meta["title_ar"]
            if meta.get("overview_ar"):
                row["overview_ar"] = meta["overview_ar"]
            if meta.get("score") is not None:
                row["score"] = meta["score"]
            if meta.get("genres"):
                from .localize import translate_genres as _tg

                row["genres"] = _tg([str(g) for g in meta["genres"]])

        if results:
            await asyncio.gather(*(_enrich(row) for row in results[:12]))
        results = _sign_cards(results)

        total = 0
        index_items: list[dict[str, Any]] = []
        if include_index:
            total, index_items = db.search(q=q, limit=limit, offset=offset, kind=kind, status=status)
            for item in index_items:
                if item.get("logo"):
                    item["logo"] = signer.sign(item["logo"])

        return {
            "query": q,
            "results": results,
            "results_total": len(results),
            "providers_status": [statuses[name] for name in selected],
            "total": total,
            "items": index_items,
            "limit": limit,
            "offset": offset,
        }

    @app.post("/resolve", response_model=ResolveResponse)
    async def resolve(payload: ResolveRequest) -> dict[str, Any]:
        request = payload.model_dump(exclude_none=True)
        try:
            result = await asyncio.wait_for(resolver.resolve(request), timeout=RESOLVE_HARD_TIMEOUT)
        except asyncio.TimeoutError:
            result = {
                "ok": False,
                "error": "resolve timed out",
                "reason": "resolve timed out",
                "attempts": [{"stage": "resolve", "provider": None, "ok": False, "error": "resolve timed out"}],
                "sources": [],
                "cached": False,
                "retry_after": None,
                "elapsed_ms": None,
            }
        if result.get("error") and not result.get("reason"):
            result["reason"] = result.get("error")
        for attempt in result.get("attempts") or []:
            if attempt.get("provider") and attempt["provider"] not in providers:
                attempt["provider"] = str(attempt["provider"])[:40]
        return result

    @app.get("/subtitles", response_model=SubtitlesResponse)
    async def subtitles(
        request: Request,
        source: str | None = Query(default=None, description="anikoto | animegg | akwam"),
        url: str | None = Query(default=None, description="Episode reference"),
        title: str | None = Query(default=None),
        media_type: str | None = Query(default=None, alias="media_type"),
        season: int | None = Query(default=None),
        episode: float | None = Query(default=None),
    ) -> dict[str, Any]:
        if not (url or title):
            raise HTTPException(status_code=422, detail="provide 'url' or 'title'")
        names = [source.strip().lower()] if source else list(providers.keys())
        unknown = [n for n in names if n not in providers]
        if unknown:
            raise HTTPException(status_code=404, detail=f"unknown source: {unknown[0]}")

        # Normalize foreign / non-http references (tt:, tmdb:, wrk_, other providers)
        # the same way /resolve does, so providers never receive a bad URL.
        raw_url = (url or "").strip()
        norm_url = raw_url
        if raw_url and not raw_url.startswith(("http://", "https://")):
            if ":" in raw_url:
                owner = raw_url.split(":", 1)[0].strip().lower()
                if owner not in providers:
                    norm_url = None
            else:
                norm_url = raw_url
        target = {"url": norm_url, "title": title, "season": season, "episode": episode,
                  "type": media_type, "media_type": media_type}

        # Cache on work + season + episode (like /resolve).
        db = getattr(request.app.state, "db", None)
        cache_key = "subs:" + "|".join(
            str(x) for x in (title or norm_url or raw_url or "", season, episode, ",".join(sorted(names)))
        )
        now = time.time()
        if db is not None:
            try:
                cached = db.get_resolver_cache(cache_key, now)
            except Exception:
                cached = None
            if cached and isinstance(cached.get("tracks"), list):
                cached["cached"] = True
                cached.pop("expires_at", None)
                return cached

        by_source: dict[str, list[dict[str, Any]]] = {}
        errors: dict[str, str] = {}

        async def _run(name: str) -> None:
            try:
                tracks = await asyncio.wait_for(providers[name].subtitles(target), timeout=20.0)
                by_source[name] = [dict(t, source=t.get("source") or name) for t in (tracks or [])]
            except Exception as exc:
                by_source[name] = []
                errors[name] = f"{type(exc).__name__}: {str(exc)[:160]}"

        await asyncio.gather(*(_run(name) for name in names))
        tracks = [t for name in names for t in by_source.get(name, [])]
        note = ""
        if not tracks:
            note = "no external subtitle tracks exposed by these sources"
        if errors:
            note = (note + "; " if note else "") + "errors: " + ", ".join(f"{k}: {v}" for k, v in errors.items())
        result = {"tracks": tracks, "by_source": by_source, "note": note, "cached": False}
        if db is not None:
            try:
                db.put_resolver_cache(cache_key, result, now + 600.0)
            except Exception:
                pass
        return result

    @app.post("/search/image")
    async def image_search(
        payload: dict[str, Any],
        limit: int = Query(default=12, ge=1, le=50),
    ) -> dict[str, Any]:
        raw = str(payload.get("image") or payload.get("image_url") or payload.get("url") or "").strip()
        if not raw:
            raise HTTPException(status_code=422, detail="provide 'image' as an http(s) URL, a data URL or base64")
        _wake_catalog()
        found = await image_search_service.recognize(raw)
        matches = found.get("matches") or []
        if not found.get("ok") or not matches:
            return {
                "ok": False,
                "provider": found.get("provider") or "trace.moe",
                "error": found.get("error") or "no match found",
                "query": "",
                "matches": [],
                "results": [],
            }
        best = matches[0]
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        for title in best.get("titles") or [best.get("title")]:
            if not title:
                continue
            try:
                page = catalog.list_works(q=title, limit=limit, offset=0)
            except Exception:
                continue
            for row in page.get("works") or []:
                wid = str(row.get("work_id") or "")
                if wid and wid in seen:
                    continue
                if wid:
                    seen.add(wid)
                row.setdefault("title_ar", "")
                row["type"] = str(row.get("media_type") or "anime").strip().lower()
                row.setdefault("id", wid)
                row.setdefault("source", "cache")
                row.setdefault("source_name", "الكاتالوج الموحد")
                row.setdefault("poster", row.get("poster") or None)
                rows.append(row)
            if rows:
                break
        return {
            "ok": True,
            "provider": found.get("provider") or "trace.moe",
            "query": best.get("title") or "",
            "similarity": best.get("similarity"),
            "episode": best.get("episode"),
            "matches": matches,
            "results": rows[:limit],
            "results_total": len(rows[:limit]),
        }

    @app.get("/news")
    async def news(
        type: str = Query(default="all", max_length=24),
        genre: str | None = Query(default=None, max_length=32),
        country: str | None = Query(default=None, max_length=32),
        limit: int = Query(default=40, ge=1, le=120),
        refresh: bool = Query(default=False),
        translate: bool = Query(default=True),
    ) -> dict[str, Any]:
        return await news_service.get(news_type=type, genre=genre, country=country, limit=limit, refresh=refresh, translate=translate)

    @app.get("/schedule", response_model=ScheduleResponse)
    async def schedule(
        days: int = Query(default=7, ge=1, le=14),
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        return await schedule_service.get_schedule(days=days, refresh=refresh)

    @app.post("/assistant/chat", response_model=AssistantResponse)
    async def assistant_chat(payload: AssistantRequest) -> dict[str, Any]:
        messages = [m.model_dump() for m in payload.messages] if payload.messages else None
        tools = [t.model_dump() for t in payload.tools] if payload.tools else None
        history = [turn.model_dump() for turn in payload.history]
        try:
            return await assistant.chat(
                message=payload.message,
                history=history,
                messages=messages,
                tools=tools,
                context=payload.context,
                api_key=payload.api_key,
            )
        except ServiceDisabled as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"assistant error: {str(exc)[:160]}")

    @app.post("/browser/execute")
    async def browser_execute(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        settings = request.app.state.settings
        key = settings.app_shared_key
        if not key:
            raise HTTPException(status_code=503, detail="APP_SHARED_KEY is not set")
        supplied = request.headers.get("x-anima-key") or ""
        if not supplied or not hmac.compare_digest(supplied, key):
            raise HTTPException(status_code=401, detail="invalid anima key")
        ok, result = await request.app.state.browser.execute(payload or {})
        return {"ok": ok, "result": result}

    # ---------------------------------------------------------------- scanning

    @app.post("/scan", status_code=202, response_model=ScanStartResponse)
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

    # ------------------------------------------------------------------ admin

    @app.post("/admin/jobs/sync", response_model=AdminSyncResponse, dependencies=[Depends(require_admin)])
    async def admin_sync(payload: AdminSyncRequest | None = None) -> dict[str, Any]:
        payload = payload or AdminSyncRequest()
        return await jobs.sync(force=payload.force, include_discovery=payload.include_discovery)

    @app.get("/admin/jobs/health", dependencies=[Depends(require_admin)])
    def admin_health() -> dict[str, Any]:
        return jobs.health()

    return app


app = create_app()
