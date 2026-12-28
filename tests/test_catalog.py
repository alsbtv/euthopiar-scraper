from __future__ import annotations

import asyncio
import json

import pytest

from app.catalog import (
    UnifiedCatalog,
    catalog_url,
    dedupe_key,
    is_junk_title,
    manifest_base,
    meta_url,
    parse_year,
    work_id_for,
)
from app.db import now_iso

from conftest import FakeFetcher


MANIFEST_J = json.dumps(
    {
        "id": "org.alpha",
        "name": "Alpha Addon",
        "version": "1.0.0",
        "types": ["series"],
        "resources": ["catalog", "stream"],
        "catalogs": [{"type": "series", "id": "top", "name": "Top"}],
    }
)
MANIFEST_B = json.dumps(
    {
        "id": "org.beta",
        "name": "Beta Addon",
        "version": "1.0.0",
        "types": ["series"],
        "resources": ["catalog"],
        "catalogs": [{"type": "series", "id": "all", "name": "All"}],
    }
)
MANIFEST_SEARCH_ONLY = json.dumps(
    {
        "id": "org.search",
        "name": "Search Only",
        "version": "1.0.0",
        "types": ["movie"],
        "resources": ["catalog"],
        "catalogs": [{"type": "movie", "id": "s", "name": "S", "extra": [{"name": "search", "isRequired": True}]}],
    }
)


def _seed_manifests(db):
    now = now_iso()
    repo_a = "https://alpha.test/manifest.json"
    repo_b = "https://beta.test/manifest.json"
    repo_s = "https://search.test/manifest.json"
    for url in (repo_a, repo_b, repo_s):
        db.upsert_repo(url, kind="stremio")
    # Directly insert items to keep the test focused on the catalog layer.
    rows = [
        ("itm_a", "repo_a", repo_a, "org.alpha", "Alpha Addon", json.dumps([{"type": "series", "id": "top"}])),
        ("itm_b", "repo_b", repo_b, "org.beta", "Beta Addon", json.dumps([{"type": "series", "id": "all"}])),
        (
            "itm_s",
            "repo_s",
            repo_s,
            "org.search",
            "Search Only",
            json.dumps([{"type": "movie", "id": "s", "extra": [{"name": "search", "isRequired": True}]}]),
        ),
    ]
    for item_id, repo_id, repo_url, addon_id, name, catalogs in rows:
        db._conn.execute(
            "INSERT INTO items (id, repo_id, repo_url, kind, addon_id, name, catalogs, status, first_seen, last_seen, updated_at) "
            "VALUES (?, ?, ?, 'stremio', ?, ?, ?, 'ok', ?, ?, ?)",
            (item_id, repo_id, repo_url, addon_id, name, catalogs, now, now, now),
        )
    db._conn.commit()


def test_dedupe_key_folds_case_punctuation_and_season_words():
    a = dedupe_key("Naruto: Shippuden", 2007, "series")
    b = dedupe_key("naruto shippuden season 2", 2007, "series")
    assert a == b == "series::naruto shippuden"
    assert dedupe_key("Naruto", 2002, "movie") != dedupe_key("Naruto", 2002, "series")


def test_dedupe_key_keeps_arabic_titles_distinct():
    key = dedupe_key("الماسة الحمراء", 2020, "movie")
    assert key.startswith("movie::")
    assert key != dedupe_key("الماسة الزرقاء", 2020, "movie")


def test_dedupe_key_falls_back_for_empty_title():
    assert dedupe_key("", None, "movie").startswith("movie::")
    assert dedupe_key("!!!", None, "movie").startswith("movie::")


def test_junk_titles_are_rejected():
    assert is_junk_title("Loading...") is True
    assert is_junk_title("Kinopoisk рейтинг") is True
    assert is_junk_title("2026 · Venice · In competition") is True
    assert is_junk_title("12345") is True
    assert is_junk_title("x") is True
    assert is_junk_title("Naruto") is False
    assert is_junk_title("الماسة الحمراء") is False


def test_parse_year_reads_release_strings_and_ignores_noise():
    assert parse_year("2019-2023") == 2019
    assert parse_year("2022") == 2022
    assert parse_year("S01") is None
    assert parse_year(None, "2021-05-01") == 2021
    assert parse_year(1999) == 1999
    assert parse_year(1800) is None


def test_url_helpers_normalize_manifest_and_skip():
    assert manifest_base("https://x.test/addon/manifest.json") == "https://x.test/addon"
    assert manifest_base("https://x.test/addon") == "https://x.test/addon"
    assert catalog_url("https://x.test", "series", "top") == "https://x.test/catalog/series/top.json"
    assert catalog_url("https://x.test/", "series", "top", skip=100) == "https://x.test/catalog/series/top/skip=100.json"
    assert meta_url("https://x.test/", "series", "tt1") == "https://x.test/meta/series/tt1.json"


def test_work_id_is_stable():
    key = dedupe_key("Dark", 2017, "series")
    assert work_id_for(key) == work_id_for(dedupe_key("DARK", 2017, "series"))
    assert work_id_for(key).startswith("wrk_")


def test_seed_tasks_queues_every_browsable_catalog(db, make_settings):
    _seed_manifests(db)
    settings = make_settings(cache_worker_enabled=False)
    catalog = UnifiedCatalog(db, FakeFetcher({}), settings)
    seeded = catalog.seed_tasks()
    assert seeded["catalogs_queued"] == 2
    assert seeded["duplicates_skipped"] == 1
    again = catalog.seed_tasks()
    assert again["catalogs_queued"] == 0
    assert again["duplicates_skipped"] == 3


def test_run_batch_dedupes_works_and_merges_episodes(db, make_settings):
    _seed_manifests(db)
    alpha_meta = {
        "metas": [
            {"id": "tt1", "type": "series", "name": "Naruto Shippuden", "poster": "p1", "releaseInfo": "2007", "imdbRating": "8.7"},
            {"id": "tt2", "type": "series", "name": "Dark", "poster": "p2", "releaseInfo": "2017"},
        ]
    }
    beta_meta = {
        "metas": [
            {"id": "k1", "type": "series", "name": "naruto shippuden season 2", "poster": "p3", "releaseInfo": "2007"},
            {"id": "k2", "type": "series", "name": "Dark: The Movie", "poster": "p4", "releaseInfo": "2019"},
        ]
    }
    detail_dark = {
        "meta": {
            "id": "tt2",
            "type": "series",
            "name": "Dark",
            "releaseInfo": "2017",
            "videos": [
                {"season": 1, "episode": 1, "name": "Secrets"},
                {"season": 1, "episode": 2, "name": "Lies"},
                {"season": 0, "episode": 0, "name": "Trailer"},
            ],
        }
    }
    responses = {
        "https://alpha.test/catalog/series/top.json": (200, json.dumps(alpha_meta), "application/json"),
        "https://beta.test/catalog/series/all.json": (200, json.dumps(beta_meta), "application/json"),
        "https://alpha.test/meta/series/tt2.json": (200, json.dumps(detail_dark), "application/json"),
    }
    settings = make_settings(cache_worker_enabled=False, cache_meta_budget=10)
    fetcher = FakeFetcher(responses)
    catalog = UnifiedCatalog(db, fetcher, settings)
    catalog.seed_tasks()

    first = asyncio.run(catalog.run_batch(batch=10))
    assert first["processed"] == 2
    assert first["ok"] == 2
    status = catalog.status()
    # Naruto Shippuden merged into one work, Dark and Dark: The Movie stay separate.
    assert status["works_total"] == 3
    assert status["work_sources_total"] == 4

    works = catalog.list_works(q="naruto")["works"]
    assert len(works) == 1
    naruto = works[0]
    assert naruto["sources_count"] == 2
    assert naruto["imdb_id"] == ""
    assert naruto["rating"] == 8.7

    second = asyncio.run(catalog.run_batch(batch=10))
    assert second["processed"] == 4  # one meta task per addon entry
    dark = catalog.list_works(q="Dark")["works"]
    dark_row = [w for w in dark if w["title"] == "Dark"][0]
    assert dark_row["episode_count"] == 2
    episodes = catalog.episodes_for(dark_row["work_id"])
    assert [(e["season"], e["episode"]) for e in episodes] == [(1, 1.0), (1, 2.0)]
    assert catalog.status()["episodes_total"] == 2


def test_failed_task_is_retried_then_marked_failed(db, make_settings):
    _seed_manifests(db)
    settings = make_settings(cache_worker_enabled=False, cache_max_attempts=2, cache_meta_budget=0)
    fetcher = FakeFetcher({})  # everything 404
    catalog = UnifiedCatalog(db, fetcher, settings)
    catalog.seed_tasks()
    asyncio.run(catalog.run_batch(batch=10))
    status = catalog.status()
    assert status["tasks_failed"] == 0
    assert status["tasks_pending"] == 2
    asyncio.run(catalog.run_batch(batch=10))
    status = catalog.status()
    assert status["tasks_failed"] == 2
    assert status["works_total"] == 0
    rows = catalog._rows("SELECT error FROM cache_tasks")  # noqa: SLF001
    assert all(row["error"] for row in rows)


def test_invalid_json_marks_error(db, make_settings):
    _seed_manifests(db)
    responses = {
        "https://alpha.test/catalog/series/top.json": (200, "not json", "application/json"),
        "https://beta.test/catalog/series/all.json": (200, "{}", "application/json"),
    }
    settings = make_settings(cache_worker_enabled=False, cache_max_attempts=1)
    catalog = UnifiedCatalog(db, FakeFetcher(responses), settings)
    catalog.seed_tasks()
    asyncio.run(catalog.run_batch(batch=10))
    errors = {row["id"]: row["error"] for row in catalog._rows("SELECT id, error FROM cache_tasks")}  # noqa: SLF001
    assert "invalid json" in errors.values()


def test_bootstrap_sections_come_from_cache(db, make_settings):
    _seed_manifests(db)
    responses = {
        "https://alpha.test/catalog/series/top.json": (
            200,
            json.dumps({"metas": [{"id": "tt1", "type": "series", "name": "One Piece", "poster": "p"}]}),
            "application/json",
        ),
        "https://beta.test/catalog/series/all.json": (
            200,
            json.dumps({"metas": [{"id": "b1", "type": "series", "name": "Bleach", "poster": "q"}]}),
            "application/json",
        ),
    }
    settings = make_settings(cache_worker_enabled=False, cache_meta_budget=0)
    catalog = UnifiedCatalog(db, FakeFetcher(responses), settings)
    catalog.seed_tasks()
    asyncio.run(catalog.run_batch(batch=10))
    sections = catalog.bootstrap_sections(limit=5)
    ids = [s["id"] for s in sections]
    assert ids == ["trending", "fresh", "popular"]
    titles = {card["title"] for card in sections[0]["items"]}
    assert titles == {"One Piece", "Bleach"}
    assert sections[0]["items"][0]["source"] == "cache"


def test_status_reports_progress(db, make_settings):
    _seed_manifests(db)
    settings = make_settings(cache_worker_enabled=False)
    catalog = UnifiedCatalog(db, FakeFetcher({}), settings)
    empty = catalog.status()
    assert empty["works_total"] == 0
    assert empty["progress_percent"] == 0.0
    catalog.seed_tasks()
    assert catalog.status()["tasks_pending"] == 2
