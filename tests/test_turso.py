import asyncio
import gzip
import json

from app.db import Database
from app.models import ParsedItem
from app.classify import build_coverage
from app.snapshot import load_snapshot_into_db, read_snapshot, write_snapshot
from app.turso import TursoClient, TursoMirror, decode_result, decode_value, encode_arg, encode_stmt


def test_encode_and_decode_arguments():
    assert encode_arg(None) == {"type": "null"}
    assert encode_arg(True) == {"type": "integer", "value": "1"}
    assert encode_arg(7) == {"type": "integer", "value": "7"}
    assert encode_arg(1.5) == {"type": "float", "value": 1.5}
    assert encode_arg({"a": 1})["type"] == "text"
    assert encode_stmt("SELECT ?", ["x"])["args"][0]["value"] == "x"
    assert decode_value({"type": "integer", "value": "42"}) == 42
    assert decode_value({"type": "null"}) is None
    result = decode_result(
        {"type": "ok", "response": {"type": "execute", "result": {"cols": [{"name": "a"}], "rows": [[{"type": "integer", "value": "1"}]], "affected_row_count": 1}}}
    )
    assert result["rows"] == [{"a": 1}]


class FakeTursoTransport:
    """Simulates the Turso /v2/pipeline HTTP endpoint."""

    def __init__(self, select_rows=None):
        self.calls = []
        self.select_rows = select_rows or {}

    async def __call__(self, endpoint, token, payload):
        self.calls.append({"endpoint": endpoint, "token": token, "payload": payload})
        results = []
        for request in payload["requests"]:
            sql = request["stmt"]["sql"].strip()
            key = next((k for k in self.select_rows if sql.upper().startswith(f"SELECT {k}".upper())), None) if sql.upper().startswith("SELECT") else None
            if key:
                cols, rows = self.select_rows[key]
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": c} for c in cols],
                                "rows": [[{"type": "text", "value": v} if not isinstance(v, int) else {"type": "integer", "value": str(v)} for v in row] for row in rows],
                                "affected_row_count": len(rows),
                            },
                        },
                    }
                )
            else:
                results.append(
                    {"type": "ok", "response": {"type": "execute", "result": {"cols": [], "rows": [], "affected_row_count": 1}}}
                )
        return {"results": results}


def test_turso_client_execute_and_batch():
    transport = FakeTursoTransport({"1": (["ok"], [[1]])})
    client = TursoClient("https://db.turso.io", "token-123", transport=transport)
    assert asyncio.run(client.ping()) is True
    assert transport.calls[0]["endpoint"] == "https://db.turso.io/v2/pipeline"
    assert transport.calls[0]["token"] == "token-123"

    affected = asyncio.run(client.batch([("INSERT INTO t VALUES (?)", [1]), ("INSERT INTO t VALUES (?)", [2])]))
    assert affected == 2
    assert len(transport.calls[-1]["payload"]["requests"]) == 2

    # Empty batch does no HTTP call.
    before = len(transport.calls)
    assert asyncio.run(client.batch([])) == 0
    assert len(transport.calls) == before


def test_turso_mirror_push_and_hydrate(tmp_path):
    source = Database(tmp_path / "source.db")
    rid = source.upsert_repo("https://a.test/manifest.json", kind="js_repo", category="js_repo")
    source.replace_repo_items(
        source.get_repo(rid),
        [
            ParsedItem(
                kind="js_scraper", addon_id="anikoto", name="Anikoto", filename="https://a.test/anikoto.js",
                sources=[{"type": "scraper", "filename": "https://a.test/anikoto.js"}], stream_support=True,
            )
        ],
    )
    exported = source.export_data()

    transport = FakeTursoTransport()
    mirror = TursoMirror(TursoClient("https://db.turso.io", "tok", transport=transport), batch_size=10)
    assert mirror.enabled is True
    pushed = asyncio.run(mirror.push(source))
    assert pushed["enabled"] is True
    assert pushed["statements"] >= 2  # repo + item (schema and meta are sent in their own batches)
    sqls = [req["stmt"]["sql"] for call in transport.calls for req in call["payload"]["requests"]]
    assert any(sql.startswith("INSERT INTO items") for sql in sqls)
    assert any(sql.startswith("INSERT INTO repos") for sql in sqls)
    assert any(sql.startswith("INSERT INTO app_meta") for sql in sqls)
    meta_args = [a.get("value") for call in transport.calls for req in call["payload"]["requests"] for a in req["stmt"].get("args", [])]
    assert "last_push_at" in meta_args

    # Hydrate an empty local database from Turso rows.
    select_rows = {
        "id, url, kind": (
            ["id", "url", "kind", "name", "category", "discovered_from", "role", "status", "error", "http_status", "item_count", "last_scanned_at", "created_at", "updated_at"],
            [[exported["repos"][0][c] for c in ["id", "url", "kind", "name", "category", "discovered_from", "role", "status", "error", "http_status", "item_count", "last_scanned_at", "created_at", "updated_at"]]],
        ),
        "id, repo_id, repo_url": (
            ["id", "repo_id", "repo_url", "kind", "addon_id", "name", "description", "version", "author", "logo", "homepage", "types", "catalogs", "sources", "resources", "meta", "stream_support", "catalog_count", "source_count", "status", "error", "filename", "lang", "classification", "raw", "first_seen", "last_seen", "updated_at"],
            [[json.dumps(exported["items"][0][c], ensure_ascii=False) if isinstance(exported["items"][0][c], (list, dict)) else exported["items"][0][c] for c in ["id", "repo_id", "repo_url", "kind", "addon_id", "name", "description", "version", "author", "logo", "homepage", "types", "catalogs", "sources", "resources", "meta", "stream_support", "catalog_count", "source_count", "status", "error", "filename", "lang", "classification", "raw", "first_seen", "last_seen", "updated_at"]]],
        ),
    }
    mirror2 = TursoMirror(TursoClient("https://db.turso.io", "tok", transport=FakeTursoTransport(select_rows)))
    local = Database(tmp_path / "local.db")
    hydrated = asyncio.run(mirror2.hydrate(local))
    assert hydrated["hydrated"] is True
    assert local.count_items() == 1
    item = local.get_item("anikoto")
    assert item["name"] == "Anikoto"
    assert item["classification"] == "js"

    # Already populated cache is not hydrated again.
    again = asyncio.run(mirror2.hydrate(local))
    assert again["hydrated"] is False
    source.close()
    local.close()


def test_snapshot_roundtrip_and_classification(tmp_path):
    db = Database(tmp_path / "snap.db")
    rid = db.upsert_repo("https://index.test/repo/index.min.json", kind="aniyomi_index", category="aniyomi")
    db.replace_repo_items(
        db.get_repo(rid),
        [
            ParsedItem(
                kind="aniyomi", addon_id="eu.kanade.tachiyomi.animeextension.all.anikoto", name="Aniyomi: Anikoto",
                sources=[{"type": "aniyomi_source", "name": "Anikoto", "baseUrl": "https://anikototv.bz"}],
                stream_support=True, meta={"pkg": "pkg", "apk": "a.apk"}, raw={"pkg": "pkg"},
            )
        ],
    )
    rid2 = db.upsert_repo("https://blocked.test/manifest.json", kind="stremio_manifest", category="stremio")
    db.update_repo(rid2, status="proxy_required", error="blocked by anti-bot challenge (HTTP 403)")
    db.replace_repo_items(
        db.get_repo(rid2),
        [ParsedItem(kind="stremio", addon_id="org.b", name="Blocked", stream_support=True)],
        status="proxy_required",
        error="blocked by anti-bot challenge (HTTP 403)",
    )

    snapshot_path = tmp_path / "snapshot.json.gz"
    write_snapshot(db, snapshot_path)
    data = read_snapshot(snapshot_path)
    assert data and len(data["items"]) == 2

    fresh = Database(tmp_path / "fresh.db")
    result = load_snapshot_into_db(fresh, snapshot_path)
    assert result["loaded"] is True
    assert result["items"] == 2
    assert fresh.count_items() == 2
    assert fresh.get_item("eu.kanade.tachiyomi.animeextension.all.anikoto")["classification"] == "kotlin"
    assert fresh.get_repo_by_url("https://blocked.test/manifest.json")["status"] == "proxy_required"

    # Coverage built from the restored cache marks the blocked item as dead.
    exported = fresh.export_data()
    report = build_coverage(exported["items"], exported["repos"])
    assert report["total"] == 2
    assert report["unclassified"] == 0
    assert report["by_classification"] == {"js": 0, "kotlin": 1, "extractor": 0, "dead": 1}
    assert report["by_classification_status"]["dead"]["proxy_required"] == 1
    db.close()
    fresh.close()


def test_settings_turso_toggle(make_settings):
    off = make_settings([])
    assert off.turso_enabled is False
    on = make_settings([], turso_url="https://db.turso.io", turso_token="tok")
    assert on.turso_enabled is True
