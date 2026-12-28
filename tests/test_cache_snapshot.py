from __future__ import annotations

from pathlib import Path

from app.cache_snapshot import export_cache, load_cache
from app.catalog import UnifiedCatalog, dedupe_key, work_id_for
from app.db import Database, now_iso


def _seed(catalog: UnifiedCatalog) -> str:
    now = now_iso()
    work_id = work_id_for(dedupe_key("Dark", 2017, "series"))
    catalog._write(  # noqa: SLF001
        "INSERT INTO works (work_id, dedupe_key, title, year, media_type, poster, description, genres, rating, "
        "episode_count, sources_count, imdb_id, tmdb_id, anilist_id, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (work_id, dedupe_key("Dark", 2017, "series"), "Dark", 2017, "series", "p", "d", "[]", None, 2, 1, "", "", "", now),
    )
    catalog._write(  # noqa: SLF001
        "INSERT INTO work_sources (work_id, addon_id, source_name, meta_id, meta_type, url, updated_at) "
        "VALUES (?, 'org.a', 'A', 'tt1', 'series', '', ?)",
        (work_id, now),
    )
    for episode in (1, 2):
        catalog._write(  # noqa: SLF001
            "INSERT INTO episodes (work_id, season, episode, title, released, source, updated_at) "
            "VALUES (?, 1, ?, ?, '', 'org.a', ?)",
            (work_id, float(episode), f"e{episode}", now),
        )
    catalog._commit()  # noqa: SLF001
    return work_id


def test_export_and_load_roundtrip(tmp_path: Path, make_settings):
    settings = make_settings(cache_worker_enabled=False)
    source = Database(tmp_path / "source.db")
    src_catalog = UnifiedCatalog(source, None, settings)  # type: ignore[arg-type]
    work_id = _seed(src_catalog)
    path = tmp_path / "cache_snapshot.json.gz"
    info = export_cache(src_catalog, path)
    assert info["rows"] == {"works": 1, "work_sources": 1, "episodes": 2}
    assert path.exists() and path.stat().st_size > 0
    source.close()

    empty = Database(tmp_path / "empty.db")
    target = UnifiedCatalog(empty, None, settings)  # type: ignore[arg-type]
    loaded = load_cache(target, path)
    assert loaded["loaded"] is True
    status = target.status()
    assert status["works_total"] == 1
    assert status["episodes_total"] == 2
    assert target.episodes_for(work_id)[0]["title"] == "e1"
    # A populated cache is not overwritten by a second load.
    assert load_cache(target, path)["loaded"] is False
    # force=True reloads it.
    assert load_cache(target, path, force=True)["loaded"] is True
    empty.close()


def test_missing_snapshot_is_not_an_error(tmp_path: Path, make_settings):
    settings = make_settings(cache_worker_enabled=False)
    db = Database(tmp_path / "db.db")
    catalog = UnifiedCatalog(db, None, settings)  # type: ignore[arg-type]
    result = load_cache(catalog, tmp_path / "nope.json.gz")
    assert result["loaded"] is False
    assert "missing" in result["reason"]
    db.close()
