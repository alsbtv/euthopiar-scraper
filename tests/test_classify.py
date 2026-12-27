from pathlib import Path

from app.classify import CLASSIFICATIONS, build_coverage, classify_item
from app.snapshot import read_snapshot


def test_classify_js_scraper_and_stremio():
    js = classify_item({"kind": "js_scraper", "addon_id": "movy", "name": "Movy", "filename": "p/movy.js"}, {"status": "ok"})
    assert js["classification"] == "js"
    assert js["status"] == "ok"
    assert js["execution"] == "server"
    assert "server" in js["reason"]

    stremio = classify_item({"kind": "stremio", "addon_id": "org.x", "name": "X"}, {"status": "ok"})
    assert stremio["classification"] == "js"
    assert stremio["execution"] == "remote_addon"


def test_classify_kotlin_aniyomi():
    res = classify_item(
        {"kind": "aniyomi", "addon_id": "eu.kanade.tachiyomi.animeextension.all.anikoto", "name": "Anikoto", "meta": {"pkg": "x", "apk": "a.apk"}},
        {"status": "ok"},
    )
    assert res["classification"] == "kotlin"
    assert res["execution"] == "device"
    assert "device" in res["reason"]


def test_classify_extractor_variants():
    assert classify_item({"kind": "extractor", "addon_id": "e1", "name": "Extractor"}, {"status": "ok"})["classification"] == "extractor"
    # A JS scraper whose id/name mentions extractor is an extractor, not a plain js addon.
    res = classify_item({"kind": "js_scraper", "addon_id": "stream-extractor", "name": "Stream Extractor", "filename": "x.js"}, {"status": "ok"})
    assert res["classification"] == "extractor"
    assert res["execution"] == "server"


def test_classify_dead_from_repo_or_probe():
    dead_repo = classify_item({"kind": "stremio", "addon_id": "x", "name": "X"}, {"status": "failed", "error": "HTTP 404 error"})
    assert dead_repo["classification"] == "dead"
    assert dead_repo["status"] == "failed"
    assert "HTTP 404" in dead_repo["reason"]
    assert dead_repo["execution"] == "none"

    proxy_repo = classify_item({"kind": "js_scraper", "addon_id": "y", "name": "Y"}, {"status": "proxy_required", "error": "challenge"})
    assert proxy_repo["classification"] == "dead"
    assert proxy_repo["status"] == "proxy_required"

    probe_dead = classify_item({"kind": "js_scraper", "addon_id": "z", "name": "Z"}, {"status": "ok"}, {"ok": False, "reason": "HTTP 404 error"})
    assert probe_dead["classification"] == "dead"
    assert probe_dead["status"] == "dead"

    probe_ok = classify_item({"kind": "js_scraper", "addon_id": "z", "name": "Z"}, {"status": "ok"}, {"ok": True})
    assert probe_ok["classification"] == "js"


def test_classify_unknown_kind_raises():
    try:
        classify_item({"kind": "mystery", "addon_id": "m", "name": "M"}, {"status": "ok"})
    except ValueError as exc:
        assert "cannot classify" in str(exc)
    else:
        raise AssertionError("unknown items must not be silently classified")


def test_coverage_report_counts_and_no_unknown():
    items = [
        {"id": "1", "addon_id": "a", "name": "JS", "kind": "js_scraper", "repo_id": "r1", "repo_url": "u1", "status": "ok"},
        {"id": "2", "addon_id": "b", "name": "K", "kind": "aniyomi", "repo_id": "r1", "repo_url": "u1", "status": "ok"},
        {"id": "3", "addon_id": "c", "name": "Extractor", "kind": "extractor", "repo_id": "r1", "repo_url": "u1", "status": "ok"},
        {"id": "4", "addon_id": "d", "name": "Dead", "kind": "stremio", "repo_id": "r2", "repo_url": "u2", "status": "ok"},
        {"id": "5", "addon_id": "e", "name": "Probe dead", "kind": "js_scraper", "repo_id": "r1", "repo_url": "u1", "status": "ok"},
    ]
    repos = [{"id": "r1", "status": "ok"}, {"id": "r2", "status": "failed", "error": "HTTP 500"}]
    probes = {"5": {"ok": False, "reason": "HTTP 404"}}
    report = build_coverage(items, repos, probes)
    assert report["total"] == 5
    assert report["classified"] == 5
    assert report["unclassified"] == 0
    assert report["complete"] is True
    assert report["by_classification"] == {"js": 1, "kotlin": 1, "extractor": 1, "dead": 2}
    assert set(report["by_classification"]) == set(CLASSIFICATIONS)
    assert report["by_execution"]["device"] == 1
    assert report["by_execution"]["server"] == 2
    assert report["by_execution"]["none"] == 2
    for row in report["items"]:
        assert row["classification"] in CLASSIFICATIONS
        assert row["reason"]
        assert row["status"]


def test_real_snapshot_covers_every_item():
    snapshot_path = Path(__file__).resolve().parents[1] / "app" / "data" / "snapshot.json.gz"
    data = read_snapshot(snapshot_path)
    assert data is not None
    report = build_coverage(data["items"], data["repos"])
    assert report["total"] == len(data["items"]) == 1547
    assert report["classified"] == 1547
    assert report["unclassified"] == 0
    assert report["complete"] is True
    assert "unknown" not in report["by_classification"]
    # Every classification is within the allowed set and totals match.
    assert sum(report["by_classification"].values()) == 1547
    assert report["by_classification"]["kotlin"] == 843
    assert report["by_classification"]["js"] + report["by_classification"]["extractor"] + report["by_classification"]["dead"] == 1547 - 843
    for row in report["items"]:
        assert row["classification"] in CLASSIFICATIONS
        assert row["reason"] and row["status"]
