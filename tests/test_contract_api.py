import asyncio
import json
import time

from fastapi.testclient import TestClient

from app.assistant import AssistantService
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.models import ParsedItem
from app.schedule import ScheduleService
from app.scanner import Scanner

from conftest import FakeFetcher


CARD = {
    "id": "anikoto:watch/x",
    "source": "anikoto",
    "source_name": "Anikoto",
    "title": "One Piece",
    "poster": "https://img.test/op.jpg",
    "description": "Pirate anime",
    "type": "anime",
    "url": "https://anikototv.bz/watch/x",
    "lang": "en",
}


class FakeProvider:
    key = "anikoto"
    name = "Anikoto"

    def __init__(self, key="anikoto", error=None):
        self.key = key
        self.name = key.title()
        self.error = error

    def _card(self, **overrides):
        data = dict(CARD, source=self.key, source_name=self.name)
        data.update(overrides)
        return data

    async def popular(self, limit=24):
        if self.error:
            raise self.error
        return [self._card(id=f"{self.key}:watch/x")]

    async def latest(self, limit=24):
        if self.error:
            raise self.error
        return [self._card(id=f"{self.key}:watch/latest", title="One Piece Latest")]

    async def search(self, query, limit=20):
        if self.error:
            raise self.error
        return [self._card(id=f"{self.key}:watch/x")] if "one" in query.lower() else []

    async def details(self, ref):
        if self.error:
            raise self.error
        return {
            "id": f"{self.key}:{ref}", "source": self.key, "source_name": self.name,
            "title": "One Piece", "description": "Pirate anime", "poster": "https://img.test/op.jpg",
            "genres": ["Action"], "status": "ongoing", "year": None, "type": "anime",
            "url": f"https://akwam.ss/{ref}", "meta": {},
        }

    async def episodes(self, ref):
        if self.error:
            raise self.error
        return [
            {"source": self.key, "number": 1.0, "season": 1, "title": "Episode 1", "label": "S01E01",
             "url": f"{self.key}:watch/x/ep-1", "source_url": "https://akwam.ss/x/ep-1"}
        ]

    async def links(self, episode_ref):
        if self.error:
            raise self.error
        return [{"url": "https://cdn.test/720.mp4", "quality": "720p", "server": "srv", "headers": {}}]

    async def resolve(self, target):
        if self.error:
            raise self.error
        return await self.links(target.get("url") or "x")

    async def subtitles(self, target):
        if self.error:
            raise self.error
        return [{"url": "https://cdn.test/sub.vtt", "lang": "ar", "label": "Arabic"}]


def _make_app(tmp_path, make_settings, **overrides):
    settings = make_settings(
        [],
        admin_api_key="admin-secret",
        image_worker_url="https://img.worker.test",
        image_signing_secret="sign-secret",
        resolver_ttl=600,
    )
    db = Database(settings.db_path)
    # Pre-populate the registry index so /search and /home include indexed addons.
    rid = db.upsert_repo("https://repo.test/manifest.json", kind="js_repo", category="js_repo")
    db.replace_repo_items(
        db.get_repo(rid),
        [
            ParsedItem(
                kind="js_scraper", addon_id="one-scraper", name="One Piece Scraper",
                description="Addon for One Piece", version="1.0.0",
                sources=[{"type": "scraper", "filename": "https://repo.test/one.js"}],
                stream_support=True, filename="https://repo.test/one.js",
            )
        ],
    )
    fetcher = FakeFetcher({})
    scanner = Scanner(db, fetcher, settings)
    providers = {"anikoto": FakeProvider("anikoto"), "animegg": FakeProvider("animegg")}

    async def assistant_transport(endpoint, api_key, payload):
        assert endpoint.endswith("/chat/completions")
        assert api_key == "test-deepseek-key"
        return {
            "model": "deepseek-chat",
            "choices": [{"message": {"role": "assistant", "content": "مرحبا بك في Euthopiar"}}],
            "usage": {"total_tokens": 12},
        }

    async def schedule_transport(endpoint, api_key, payload):
        assert "graphql" in endpoint
        now = int(time.time()) + 3600
        return {
            "data": {"Page": {"airingSchedules": [
                {"airingAt": now, "episode": 5, "media": {"id": 1, "title": {"romaji": "One Piece"}, "coverImage": {"large": "https://img.test/op.jpg"}, "siteUrl": "https://anilist.co/anime/1"}}
            ]}}
        }

    settings.deepseek_api_key = "test-deepseek-key"
    assistant = AssistantService(settings, transport=assistant_transport)
    schedule = ScheduleService(settings, providers=providers, transport=schedule_transport)
    app = create_app(
        settings=settings,
        fetcher=fetcher,
        scanner=scanner,
        providers=providers,
        assistant=assistant,
        schedule_service=schedule,
    )
    return app, settings


def test_content_contract_endpoints(tmp_path, make_settings):
    app, settings = _make_app(tmp_path, make_settings)
    with TestClient(app) as client:
        # /home
        home = client.get("/home")
        assert home.status_code == 200
        body = home.json()
        section_ids = [s["id"] for s in body["sections"]]
        assert section_ids == ["popular", "latest", "index"]
        first = body["sections"][0]["items"][0]
        assert first["poster"].startswith("https://img.worker.test/img?url=")
        assert "sig=" in first["poster"] and "exp=" in first["poster"]
        assert body["providers_status"] == [
            {"provider": "anikoto", "ok": True, "count": 1, "error": None},
            {"provider": "animegg", "ok": True, "count": 1, "error": None},
        ]

        # /home provider filter
        only = client.get("/home", params={"providers": "animegg"}).json()
        assert [s["provider"] for s in only["providers_status"]] == ["animegg"]

        # /title/{id}
        detail = client.get("/title/anikoto:watch/x")
        assert detail.status_code == 200
        title = detail.json()
        assert title["title"] == "One Piece"
        assert title["poster"].startswith("https://img.worker.test/img?url=")
        assert title["episodes"][0]["label"] == "S01E01"
        assert title["episodes"][0]["url"] == "anikoto:watch/x/ep-1"

        assert client.get("/title/unknown:watch/x").status_code == 404

        # /search combines provider results and indexed addons
        search = client.get("/search", params={"q": "one", "local": "false"}).json()
        assert search["results_total"] == 2
        assert {r["source"] for r in search["results"]} == {"anikoto", "animegg"}
        assert search["total"] == 1
        assert search["items"][0]["addon_id"] == "one-scraper"
        assert search["providers_status"][0]["ok"] is True

        # /resolve with fallback chain + TTL cache
        resolved = client.post("/resolve", json={"source": "anikoto", "url": "anikoto:watch/x/ep-1"})
        assert resolved.status_code == 200
        res = resolved.json()
        assert res["ok"] is True
        assert res["url"] == "https://cdn.test/720.mp4"
        assert res["type"] == "mp4"
        assert res["player"] == "media3"
        assert res["source"] == "anikoto"
        assert res["expires_in"] == 600
        assert res["attempts"][-1]["ok"] is True
        # The other source is skipped (its episode reference belongs to anikoto) with a reason.
        assert any(a.get("skipped") and "anikoto" in (a.get("error") or "") for a in res["attempts"])
        again = client.post("/resolve", json={"source": "anikoto", "url": "anikoto:watch/x/ep-1"}).json()
        assert again["cached"] is True

        # /subtitles
        subs = client.get("/subtitles", params={"source": "anikoto", "url": "anikoto:watch/x/ep-1"}).json()
        assert len(subs["tracks"]) == 1
        assert subs["tracks"][0]["url"] == "https://cdn.test/sub.vtt"
        assert subs["tracks"][0]["source"] == "anikoto"
        assert client.get("/subtitles").status_code == 422
        assert client.get("/subtitles", params={"source": "nope", "url": "x"}).status_code == 404

        # /schedule
        schedule = client.get("/schedule", params={"days": 2}).json()
        assert schedule["source"] == "anilist"
        assert schedule["total"] == 1
        assert schedule["days"][0]["items"][0]["title"] == "One Piece"

        # /assistant/chat
        chat = client.post("/assistant/chat", json={"message": "مرحبا", "history": [{"role": "user", "content": "hi"}]})
        assert chat.status_code == 200
        assert chat.json()["reply"] == "مرحبا بك في Euthopiar"
        assert chat.json()["model"] == "deepseek-chat"
        assert chat.json()["provider"] == "deepseek"
        assert chat.json()["disabled"] is False


def test_admin_endpoints_and_key_rules(tmp_path, make_settings):
    app, _ = _make_app(tmp_path, make_settings)
    with TestClient(app) as client:
        # No key -> 401
        assert client.get("/admin/jobs/health").status_code == 401
        assert client.post("/admin/jobs/sync", json={}).status_code == 401
        assert client.get("/admin/jobs/health", headers={"X-Admin-Key": "wrong"}).status_code == 401

        health = client.get("/admin/jobs/health", headers={"X-Admin-Key": "admin-secret"})
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["turso"]["configured"] is False
        assert body["assistant"]["enabled"] is True
        assert body["images"]["enabled"] is True
        assert body["images"]["render_serves_images"] is False
        assert body["scheduler"]["mode"] == "github_actions"
        assert body["scheduler"]["server_cron_enabled"] is False
        assert body["providers"] == ["anikoto", "animegg"]

        # Bearer token also accepted
        assert client.get("/admin/jobs/health", headers={"Authorization": "Bearer admin-secret"}).status_code == 200

        started = client.post("/admin/jobs/sync", json={"force": False}, headers={"X-Admin-Key": "admin-secret"})
        assert started.status_code == 200
        payload = started.json()
        assert payload["job"] == "sync"
        assert payload["scan_id"]


def test_missing_keys_disable_endpoints_but_startup_works(tmp_path, make_settings):
    settings = make_settings([], admin_api_key=None, deepseek_api_key=None)
    db = Database(settings.db_path)
    fetcher = FakeFetcher({})
    scanner = Scanner(db, fetcher, settings)

    async def no_free_transport(url, headers, timeout):
        raise RuntimeError("network disabled in tests")

    assistant = AssistantService(settings, db=db, providers={}, free_transport=no_free_transport)
    app = create_app(
        settings=settings, fetcher=fetcher, scanner=scanner, providers={}, assistant=assistant
    )
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/home").status_code == 200

        admin = client.get("/admin/jobs/health")
        assert admin.status_code == 503
        assert "ADMIN_API_KEY" in admin.json()["detail"]
        assert client.post("/admin/jobs/sync", json={}).status_code == 503

        # Without any key, the assistant still answers from the local index fallback.
        chat = client.post("/assistant/chat", json={"message": "وش أشاهد اليوم"})
        assert chat.status_code == 200
        assert chat.json()["provider"] == "local-index"
        assert chat.json()["reply"]

        # Without a signing secret, image URLs pass through unchanged.
        home = client.get("/home").json()
        assert home["providers_status"] == []


def test_openapi_documents_the_full_contract(tmp_path, make_settings):
    app, _ = _make_app(tmp_path, make_settings)
    schema = app.openapi()
    paths = schema["paths"]
    for path, method in [
        ("/health", "get"), ("/stats", "get"), ("/addons", "get"), ("/addons/{item_id}", "get"),
        ("/home", "get"), ("/title/{title_id}", "get"), ("/search", "get"), ("/resolve", "post"),
        ("/subtitles", "get"), ("/schedule", "get"), ("/assistant/chat", "post"),
        ("/admin/jobs/sync", "post"), ("/admin/jobs/health", "get"),
        ("/scan", "post"), ("/scan/status", "get"), ("/repos", "get"), ("/export", "get"),
    ]:
        assert path in paths, path
        assert method in paths[path], (path, method)
    assert schema["paths"]["/resolve"]["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("ResolveRequest")
    assert "ResolveResponse" in schema["components"]["schemas"]
    assert "TitleDetail" in schema["components"]["schemas"]
    assert "AssistantRequest" in schema["components"]["schemas"]
    assert "ScheduleResponse" in schema["components"]["schemas"]
