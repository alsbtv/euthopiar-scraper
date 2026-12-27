from app.db import Database, item_id_for, repo_id_for
from app.models import ParsedItem


def _item(addon_id="addon.one", name="Alpha Streams", description="Streams movies", kind="stremio"):
    return ParsedItem(
        kind=kind,
        addon_id=addon_id,
        name=name,
        description=description,
        version="1.0.0",
        types=["movie"],
        catalogs=[{"type": "movie", "id": "top", "name": "Top", "extra": []}],
        sources=[{"type": "resource", "name": "stream"}],
        stream_support=True,
    )


def test_repo_item_ids_are_stable():
    assert repo_id_for("https://a.test/manifest.json") == repo_id_for("https://a.test/manifest.json")
    assert item_id_for("stremio", "https://a.test/manifest.json", "x") == item_id_for(
        "stremio", "https://a.test/manifest.json", "x"
    )
    assert item_id_for("stremio", "https://a.test/manifest.json", "x") != item_id_for(
        "stremio", "https://b.test/manifest.json", "x"
    )


def test_replace_items_upsert_and_stale_cleanup(db: Database):
    rid = db.upsert_repo("https://a.test/manifest.json", kind="stremio_manifest", category="stremio")
    repo = db.get_repo(rid)
    created, deleted = db.replace_repo_items(repo, [_item(), _item("addon.two", "Beta", "Second")])
    assert (created, deleted) == (2, 0)
    assert db.count_items() == 2
    assert db.get_repo(rid)["status"] == "ok"
    assert db.get_repo(rid)["item_count"] == 2

    # Rescan with only one addon -> the other becomes stale and is removed.
    created, deleted = db.replace_repo_items(repo, [_item("addon.one", "Alpha Streams v2", "Updated")])
    assert (created, deleted) == (1, 1)
    assert db.count_items() == 1
    assert db.get_item("addon.one")["name"] == "Alpha Streams v2"
    assert db.get_item("addon.two") is None


def test_search_fts_english_and_arabic(db: Database):
    rid = db.upsert_repo("https://a.test/manifest.json")
    repo = db.get_repo(rid)
    db.replace_repo_items(
        repo,
        [
            _item("addon.one", "Alpha Streams", "Streams movies and series"),
            _item("addon.ar", "انمي عربي", "مصادر مشاهدة الانمي والمسلسلات", kind="js_scraper"),
            _item("addon.anime", "Anime Hub", "Anime catalog", kind="aniyomi"),
        ],
    )

    total, items = db.search("alpha")
    assert total == 1 and items[0]["addon_id"] == "addon.one"

    total, items = db.search("stream")
    assert total >= 1

    total, items = db.search("انمي")
    assert total == 1 and items[0]["addon_id"] == "addon.ar"

    total, items = db.search("مشاهدة")
    assert total == 1

    # Prefix match via FTS
    total, items = db.search("anim")
    assert total >= 1
    assert any(i["addon_id"] == "addon.anime" for i in items)


def test_stats_and_export(db: Database):
    r1 = db.upsert_repo("https://a.test/manifest.json", category="stremio")
    r2 = db.upsert_repo("https://b.test/index.min.json", category="aniyomi")
    db.replace_repo_items(db.get_repo(r1), [_item()])
    db.replace_repo_items(
        db.get_repo(r2),
        [_item("pkg.ext", "Aniyomi: X", "x", kind="aniyomi")],
    )
    db.update_repo(db.get_repo(r2)["id"], status="failed", error="HTTP 404 error")

    stats = db.stats()
    assert stats["repos_total"] == 2
    assert stats["items_total"] == 2
    assert stats["items_by_kind"]["stremio"] == 1
    assert stats["items_by_kind"]["aniyomi"] == 1
    assert stats["catalogs_total"] == 2
    assert stats["viewing_sources_total"] == 2
    assert stats["repos_by_status"]["failed"] == 1
    assert stats["repos_by_status"]["ok"] == 1

    exported = db.export_data()
    assert len(exported["items"]) == 2
    assert len(exported["repos"]) == 2


def test_cache_roundtrip(db: Database):
    assert db.get_cache("https://a.test/x") is None
    db.put_cache("https://a.test/x", 200, "hello", {"etag": "abc"}, etag="abc")
    cached = db.get_cache("https://a.test/x")
    assert cached["body"] == "hello"
    assert cached["etag"] == "abc"
    db.touch_cache("https://a.test/x", 200)
    assert db.get_cache("https://a.test/x")["body"] == "hello"
