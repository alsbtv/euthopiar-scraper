import asyncio
import json

from app.db import Database
from app.models import FetchResult
from app.scanner import Scanner

from conftest import FakeFetcher


MANIFEST = json.dumps(
    {
        "id": "org.demo",
        "name": "Demo Addon",
        "description": "Demo streams",
        "version": "1.0.0",
        "types": ["movie"],
        "resources": ["catalog", {"name": "stream", "types": ["movie"]}],
        "catalogs": [{"type": "movie", "id": "demo", "name": "Demo"}],
    }
)
JS_REPO = json.dumps(
    {
        "name": "JS Repo",
        "scrapers": [
            {"id": "s1", "name": "Scraper One", "filename": "s1.js", "supportedTypes": ["movie"]},
            {"id": "x1", "name": "Link Extractor", "filename": "extractor.js"},
        ],
    }
)
ANIYOMI = json.dumps(
    [
        {
            "name": "Aniyomi: One",
            "pkg": "eu.kanade.tachiyomi.animeextension.all.one",
            "apk": "one.apk",
            "version": "1.0",
            "lang": "all",
            "sources": [{"name": "One", "lang": "all", "id": "1", "baseUrl": "https://one.test"}],
        }
    ]
)
CSV = (
    "id,slug,manifest_url\n"
    "1,one,https://derived-one.test/manifest.json\n"
    "2,two,https://derived-two.test/manifest.json\n"
    "3,bad,https://derived-bad.test/manifest.json\n"
)

A = "https://seed-a.test/manifest.json"
B = "https://seed-b.test/manifest.json"
C = "https://seed-c.test/index.min.json"
D = "https://seed-d.test/dir.csv"
DERIVED_ONE = "https://derived-one.test/manifest.json"
DERIVED_TWO = "https://derived-two.test/manifest.json"
DERIVED_BAD = "https://derived-bad.test/manifest.json"


def _setup(tmp_path):
    settings = None
    return settings


def test_full_scan_statuses_discovery_and_rescan(tmp_path, make_settings):
    sources = [
        {"url": A, "kind": "stremio_manifest", "category": "stremio"},
        {"url": B, "kind": "js_repo", "category": "js_repo"},
        {"url": C, "kind": "aniyomi_index", "category": "aniyomi"},
        {"url": D, "kind": "stremio_csv", "category": "directory", "role": "discovery"},
        {"url": "https://blocked.test/manifest.json", "kind": "stremio_manifest", "category": "stremio"},
    ]
    settings = make_settings(sources)
    db = Database(settings.db_path)
    responses = {
        A: (200, MANIFEST, "application/json"),
        B: (200, JS_REPO, "application/json"),
        C: (200, ANIYOMI, "application/json"),
        D: (200, CSV, "text/csv"),
        "https://blocked.test/manifest.json": FetchResult(
            url="https://blocked.test/manifest.json",
            ok=False,
            status_code=403,
            needs_proxy=True,
            error="blocked by anti-bot challenge (HTTP 403)",
        ),
        DERIVED_ONE: (200, MANIFEST.replace("org.demo", "org.derived.one"), "application/json"),
        DERIVED_TWO: (500, "oops", "text/plain"),
        DERIVED_BAD: (404, "not found", "text/plain"),
    }
    fetcher = FakeFetcher(responses)
    scanner = Scanner(db, fetcher, settings)

    scan_id = asyncio.run(scanner.execute_scan())
    scan = db.get_scan(scan_id)
    assert scan["status"] == "completed"
    assert scan["repos_total"] == 8  # 5 seeds + 3 derived
    assert scan["repos_ok"] == 5
    assert scan["repos_failed"] == 2
    assert scan["repos_proxy"] == 1
    assert scan["discovered"] == 3

    stats = db.stats()
    # 1 stremio + 2 js (scraper + extractor) + 1 aniyomi + 1 derived stremio = 5 items
    assert stats["items_total"] == 5
    assert stats["items_by_kind"]["stremio"] == 2
    assert stats["items_by_kind"]["js_scraper"] == 1
    assert stats["items_by_kind"]["extractor"] == 1
    assert stats["items_by_kind"]["aniyomi"] == 1
    assert stats["repos_by_status"]["proxy_required"] == 1
    assert stats["repos_by_status"]["failed"] == 2

    repos = {r["url"]: r for r in db.list_repos(limit=50)[1]}
    assert repos["https://blocked.test/manifest.json"]["status"] == "proxy_required"
    assert "challenge" in repos["https://blocked.test/manifest.json"]["error"]
    assert repos[DERIVED_ONE]["status"] == "ok"
    assert repos[DERIVED_ONE]["discovered_from"] == D

    # JSON export file exists and contains the unified index.
    exported = json.loads(settings.export_path.read_text(encoding="utf-8"))
    assert len(exported["items"]) == 5
    assert exported["stats"]["repos_total"] == 8

    # Rescan while derived-one fails: previous items are kept and the repo is marked failed.
    responses[DERIVED_ONE] = (404, "gone", "text/plain")
    scan_id2 = asyncio.run(scanner.execute_scan())
    scan2 = db.get_scan(scan_id2)
    assert scan2["status"] == "completed"
    assert db.count_items() == 5
    assert db.get_item("org.derived.one") is not None
    assert db.get_repo_by_url(DERIVED_ONE)["status"] == "failed"

    # Rescan with a changed manifest id: the stale item is removed.
    responses[DERIVED_ONE] = (200, MANIFEST.replace("org.demo", "org.derived.new"), "application/json")
    asyncio.run(scanner.execute_scan())
    assert db.count_items() == 5
    assert db.get_item("org.derived.one") is None
    assert db.get_item("org.derived.new") is not None
    db.close()


def test_scan_failure_keeps_previous_items(tmp_path, make_settings):
    sources = [{"url": A, "kind": "stremio_manifest", "category": "stremio"}]
    settings = make_settings(sources)
    db = Database(settings.db_path)
    responses = {A: (200, MANIFEST, "application/json")}
    fetcher = FakeFetcher(responses)
    scanner = Scanner(db, fetcher, settings)

    asyncio.run(scanner.execute_scan(include_discovery=False))
    assert db.count_items() == 1

    responses[A] = FetchResult(url=A, ok=False, status_code=503, error="HTTP 503 error")
    asyncio.run(scanner.execute_scan(include_discovery=False))
    assert db.count_items() == 1  # old items kept
    repo = db.get_repo_by_url(A)
    assert repo["status"] == "failed"
    assert repo["error"] == "HTTP 503 error"
    db.close()


def test_parse_failure_is_reported(tmp_path, make_settings):
    sources = [{"url": A, "kind": "stremio_manifest", "category": "stremio"}]
    settings = make_settings(sources)
    db = Database(settings.db_path)
    fetcher = FakeFetcher({A: (200, "not a valid manifest payload", "text/plain")})
    scanner = Scanner(db, fetcher, settings)
    asyncio.run(scanner.execute_scan(include_discovery=False))
    repo = db.get_repo_by_url(A)
    assert repo["status"] == "failed"
    assert repo["error"].startswith("parse error:")
    assert db.count_items() == 0
    db.close()
