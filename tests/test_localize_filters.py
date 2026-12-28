from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from app.catalog import UnifiedCatalog, dedupe_key, normalize_media_type, work_id_for
from app.config import Settings
from app.db import Database, now_iso
from app.localize import translate_genres
from app.main import create_app
from app.translate import TranslateService


def test_normalize_media_type_maps_tv_to_series():
    assert normalize_media_type("tv") == "series"
    assert normalize_media_type("TV") == "series"
    assert normalize_media_type("series") == "series"
    assert normalize_media_type("movie") == "movie"
    assert normalize_media_type("anime") == "anime"


def test_translate_genres_handles_english_and_russian():
    genres = translate_genres(["Приключения", "Action", "боевик", "Unknown Genre"])
    assert genres == ["مغامرة", "أكشن", "Unknown Genre"]


def _insert_work(catalog: UnifiedCatalog, title: str, media_type: str, episodes: int = 2) -> str:
    now = now_iso()
    key = dedupe_key(title, 2020, media_type)
    work_id = work_id_for(key)
    catalog._write(  # noqa: SLF001
        "INSERT INTO works (work_id, dedupe_key, title, year, media_type, poster, description, genres, "
        "rating, episode_count, sources_count, imdb_id, tmdb_id, anilist_id, title_ar, overview_ar, genres_ar, updated_at) "
        "VALUES (?, ?, ?, 2020, ?, '', '', ?, NULL, ?, 1, '', '', '', '', '', ?, ?)",
        (work_id, key, title, media_type, json.dumps(["Приключения", "Action"]), episodes, json.dumps(translate_genres(["Приключения", "Action"]), ensure_ascii=False), now),
    )
    for ep in range(1, episodes + 1):
        catalog._write(  # noqa: SLF001
            "INSERT INTO episodes (work_id, season, episode, title, released, source, updated_at) "
            "VALUES (?, 1, ?, ?, '', 'test', ?)",
            (work_id, float(ep), f"e{ep}", now),
        )
    catalog._commit()  # noqa: SLF001
    return work_id


def test_excluded_types_are_filtered_from_works_status_and_bootstrap(tmp_path, make_settings):
    settings = make_settings(cache_worker_enabled=False)
    db = Database(tmp_path / "db.db")
    catalog = UnifiedCatalog(db, None, settings)  # type: ignore[arg-type]
    _insert_work(catalog, "Naruto", "anime", 3)
    _insert_work(catalog, "Dark", "tv", 2)
    _insert_work(catalog, "Sports Show", "sports", 5)
    _insert_work(catalog, "Jav Thing", "jav", 1)

    status = catalog.status()
    assert status["works_total"] == 2
    assert status["episodes_total"] == 5
    assert status["by_type"] == {"anime": 1, "series": 1}
    assert status["works_excluded"] == 2

    listed = catalog.list_works(limit=10)
    assert listed["total"] == 2
    assert {row["title"] for row in listed["works"]} == {"Naruto", "Dark"}
    series = catalog.list_works(media_type="series")
    assert [row["title"] for row in series["works"]] == ["Dark"]
    anime = catalog.list_works(media_type="anime")
    assert anime["works"][0]["genres"] == ["مغامرة", "أكشن"]
    assert anime["works"][0]["genres_original"] == ["Приключения", "Action"]

    sections = catalog.bootstrap_sections(limit=10)
    titles = {card["title"] for section in sections for card in section["items"]}
    assert "Sports Show" not in titles and "Jav Thing" not in titles
    assert {"Naruto", "Dark"} <= titles
    assert catalog.status()["works_total"] == 2
    db.close()


def test_normalize_media_types_merges_tv_into_series(tmp_path, make_settings):
    settings = make_settings(cache_worker_enabled=False)
    db = Database(tmp_path / "db.db")
    catalog = UnifiedCatalog(db, None, settings)  # type: ignore[arg-type]
    tv_id = _insert_work(catalog, "Dark", "tv", 2)
    # A second row under the canonical series key with the same title.
    _insert_work(catalog, "Dark", "series", 1)
    result = catalog.normalize_media_types()
    assert result["merged"] + result["renamed"] >= 1
    rows = catalog.list_works(q="Dark", media_type="series")["works"]
    assert len(rows) == 1
    assert rows[0]["media_type"] == "series"
    assert rows[0]["dedupe_key"] == "series::dark"
    assert rows[0]["episode_count"] >= 2
    assert tv_id
    db.close()


def test_translate_service_caches_and_uses_transport(tmp_path, make_settings):
    settings = make_settings(cache_worker_enabled=False)
    db = Database(tmp_path / "db.db")
    calls: list[str] = []

    async def transport(method, url, payload, timeout):
        calls.append(url)
        body = json.dumps({"responseData": {"translatedText": "ناروتو نينجا"}, "responseStatus": 200})
        return 200, body

    service = TranslateService(settings, db=db, transport=transport)
    first = asyncio.run(service.translate("Naruto is a ninja"))
    assert first["text"] == "ناروتو نينجا"
    assert first["cached"] is False
    second = asyncio.run(service.translate("Naruto is a ninja"))
    assert second["cached"] is True
    assert len(calls) == 1
    arabic = asyncio.run(service.translate("ناروتو"))
    assert arabic["text"] == "ناروتو"
    db.close()


def test_translate_endpoint_returns_translated_text(tmp_path, make_settings):
    settings = make_settings(cache_worker_enabled=False, translate_enabled=True)
    db = Database(tmp_path / "db.db")
    app = create_app(settings=settings, translate_service=TranslateService(settings, db=db, transport=_ok_transport))
    with TestClient(app) as client:
        resp = client.get("/translate", params={"text": "Naruto is a ninja"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["text"] == "ناروتو نينجا"
        assert data["original"] == "Naruto is a ninja"
        post = client.post("/translate", json={"text": "Naruto is a ninja"})
        assert post.status_code == 200
        assert post.json()["cached"] is True
        missing = client.get("/translate")
        assert missing.status_code == 422
    db.close()


async def _ok_transport(method, url, payload, timeout):
    return 200, json.dumps({"responseData": {"translatedText": "ناروتو نينجا"}, "responseStatus": 200})
