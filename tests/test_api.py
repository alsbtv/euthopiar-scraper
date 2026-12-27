import json
import time

from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.scanner import Scanner

from conftest import FakeFetcher


MANIFEST = json.dumps(
    {
        "id": "org.api.addon",
        "name": "API Addon",
        "description": "Arabic انمي and movies",
        "version": "1.2.0",
        "types": ["movie"],
        "resources": [{"name": "stream", "types": ["movie"]}],
        "catalogs": [{"type": "movie", "id": "api", "name": "API Catalog"}],
    }
)
JS_REPO = json.dumps(
    {
        "name": "JS",
        "scrapers": [{"id": "searcher", "name": "محرك البحث", "filename": "searcher.js"}],
    }
)
A = "https://a.test/manifest.json"
B = "https://b.test/manifest.json"


def _client(tmp_path, make_settings):
    sources = [
        {"url": A, "kind": "stremio_manifest", "category": "stremio"},
        {"url": B, "kind": "js_repo", "category": "js_repo"},
    ]
    settings = make_settings(sources)
    db = Database(settings.db_path)
    fetcher = FakeFetcher({A: (200, MANIFEST, "application/json"), B: (200, JS_REPO, "application/json")})
    scanner = Scanner(db, fetcher, settings)
    app = create_app(settings=settings, fetcher=fetcher, scanner=scanner)
    return TestClient(app)


def test_endpoints_flow(tmp_path, make_settings):
    with _client(tmp_path, make_settings) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["database"] is True

        # Start scan, then wait for completion.
        started = client.post("/scan", json={"force": False})
        assert started.status_code == 202
        assert started.json()["status"] == "running"
        scan_id = started.json()["scan_id"]

        status = {}
        for _ in range(100):
            status = client.get("/scan/status").json()
            if not status["running"] and status["scan"] and status["scan"]["status"] == "completed":
                break
            time.sleep(0.05)
        assert status["scan"]["id"] == scan_id
        assert status["scan"]["status"] == "completed"
        assert status["scan"]["repos_ok"] == 2
        assert status["scan"]["progress_percent"] == 100.0

        stats = client.get("/stats").json()
        assert stats["repos_total"] == 2
        assert stats["items_total"] == 2
        assert stats["items_by_kind"] == {"stremio": 1, "js_scraper": 1}
        assert stats["catalogs_total"] == 1
        assert stats["viewing_sources_total"] == 2

        listing = client.get("/addons").json()
        assert listing["total"] == 2
        assert len(listing["items"]) == 2

        only_js = client.get("/addons", params={"kind": "js_scraper"}).json()
        assert only_js["total"] == 1
        assert only_js["items"][0]["addon_id"] == "searcher"

        item_id = only_js["items"][0]["id"]
        detail = client.get(f"/addons/{item_id}").json()
        assert detail["name"] == "محرك البحث"
        assert detail["repo"]["url"] == B
        assert detail["sources"][0]["filename"] == "https://b.test/searcher.js"

        by_addon_id = client.get("/addons/org.api.addon").json()
        assert by_addon_id["kind"] == "stremio"
        assert by_addon_id["catalogs"][0]["id"] == "api"

        assert client.get("/addons/does-not-exist").status_code == 404

        search_en = client.get("/search", params={"q": "API"}).json()
        assert search_en["total"] == 1
        assert search_en["items"][0]["addon_id"] == "org.api.addon"

        search_ar = client.get("/search", params={"q": "محرك"}).json()
        assert search_ar["total"] == 1
        assert search_ar["items"][0]["addon_id"] == "searcher"

        search_kind = client.get("/search", params={"q": "api", "kind": "js_scraper"}).json()
        assert search_kind["total"] == 0

        repos = client.get("/repos").json()
        assert repos["total"] == 2
        assert all(r["status"] == "ok" for r in repos["repos"])

        exported = client.get("/export").json()
        assert len(exported["items"]) == 2

        scan_status = client.get("/scan/status", params={"scan_id": scan_id}).json()
        assert scan_status["scan"]["id"] == scan_id
        assert client.get("/scan/status", params={"scan_id": "missing"}).status_code == 404
