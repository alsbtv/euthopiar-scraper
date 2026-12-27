import json

import pytest

from app.parsers import (
    ParseError,
    extract_urls_from_html,
    extract_urls_from_text,
    parse_aniyomi_index,
    parse_html_directory,
    parse_js_repo,
    parse_payload,
    parse_stremio_csv,
    parse_stremio_manifest,
)


STREMIO_MANIFEST = {
    "id": "org.test.addon",
    "name": "Test Addon",
    "description": "Streams things",
    "version": "1.2.3",
    "logo": "https://example.org/logo.png",
    "types": ["movie", "series"],
    "idPrefixes": ["tt"],
    "resources": [
        "catalog",
        {"name": "stream", "types": ["movie", "series"], "idPrefixes": ["tt"]},
        {"name": "subtitles", "types": ["movie"]},
    ],
    "catalogs": [
        {"type": "movie", "id": "top", "name": "Top Movies", "extra": [{"name": "genre", "options": ["Action", "Drama"]}]}
    ],
    "behaviorHints": {"adult": False},
}


def test_parse_stremio_manifest_normalizes_resources_and_catalogs():
    item = parse_stremio_manifest(STREMIO_MANIFEST, "https://addon.test/manifest.json")
    assert item.kind == "stremio"
    assert item.addon_id == "org.test.addon"
    assert item.name == "Test Addon"
    assert item.types == ["movie", "series"]
    assert item.stream_support is True
    assert item.catalog_count == 1
    assert item.catalogs[0]["extra"][0]["options"] == ["Action", "Drama"]
    assert item.source_count == 1
    assert item.sources[0]["name"] == "stream"
    assert item.meta["hasSubtitles"] is True
    assert item.meta["manifestUrl"] == "https://addon.test/manifest.json"


def test_parse_stremio_manifest_requires_id_and_name():
    with pytest.raises(ParseError):
        parse_stremio_manifest({"id": "x"}, "https://a/manifest.json")
    with pytest.raises(ParseError):
        parse_stremio_manifest({"name": "x"}, "https://a/manifest.json")


def test_parse_js_repo_dict_and_extractor_detection():
    payload = {
        "name": "Repo",
        "version": "2.0.0",
        "scrapers": [
            {
                "id": "movy",
                "name": "Movy",
                "version": "1.8.1",
                "filename": "providers/movy.js",
                "supportedTypes": ["movie", "tv", "anime"],
                "formats": ["m3u8", "mp4"],
                "contentLanguage": ["en", "ar"],
            },
            {
                "id": "stream-extractor",
                "name": "Stream Extractor",
                "filename": "extractors/stream.js",
            },
        ],
    }
    outcome = parse_js_repo(payload, "https://repo.test/main/manifest.json")
    assert outcome.kind == "js_repo"
    assert len(outcome.items) == 2
    movy, extractor = outcome.items
    assert movy.kind == "js_scraper"
    assert movy.addon_id == "movy"
    assert movy.filename == "https://repo.test/main/providers/movy.js"
    assert movy.stream_support is True
    assert movy.source_count == 1
    assert movy.sources[0]["formats"] == ["m3u8", "mp4"]
    assert movy.lang == "en,ar"
    assert extractor.kind == "extractor"


def test_parse_js_repo_rejects_empty():
    with pytest.raises(ParseError):
        parse_js_repo({"name": "empty", "scrapers": []}, "https://repo.test/manifest.json")


def test_parse_aniyomi_index():
    payload = [
        {
            "name": "Aniyomi: Anikoto",
            "pkg": "eu.kanade.tachiyomi.animeextension.all.anikoto",
            "apk": "aniyomi-all.anikoto-v16.84.apk",
            "lang": "all",
            "code": 84,
            "version": "16.84",
            "nsfw": 0,
            "sources": [
                {"name": "Anikoto", "lang": "all", "id": "6307843123091083312", "baseUrl": "https://anikototv.bz"}
            ],
        }
    ]
    outcome = parse_aniyomi_index(payload, "https://repo.test/index.min.json")
    assert outcome.kind == "aniyomi_index"
    item = outcome.items[0]
    assert item.kind == "aniyomi"
    assert item.addon_id.startswith("eu.kanade.tachiyomi")
    assert item.sources[0]["baseUrl"] == "https://anikototv.bz"
    assert item.source_count == 1
    assert item.meta["apk"].endswith(".apk")


def test_parse_stremio_csv_extracts_manifest_urls():
    csv_text = (
        'id,stremio_id,slug,name,description,version,canonical_url,manifest_url,types\n'
        '"1","a","b","Addon B","d","1.0.0","https://dir/addon/b","https://addon-b.test/manifest.json","movie"\n'
        '"2","c","d","Addon D","d","1.0.0","https://dir/addon/d","stremio://addon-d.test/manifest.json","tv"\n'
    )
    outcome = parse_stremio_csv(csv_text)
    assert outcome.kind == "stremio_csv"
    assert outcome.derived_urls == [
        "https://addon-b.test/manifest.json",
        "https://addon-d.test/manifest.json",
    ]


def test_extract_urls_from_html_uses_selectolax_and_filters_noise():
    html = """
    <html><head><title>List</title></head><body>
      <a href="https://a.test/manifest.json">A</a>
      <a href="stremio://b.test/manifest.json">B</a>
      <a href="/repo/index.min.json">C</a>
      <a href="https://c.test/logo.png">logo</a>
      <p>see https://d.test/manifest.json.</p>
      <p>not a url https://example.com/manifest.json</p>
    </body></html>
    """
    urls = extract_urls_from_html(html, "https://site.test/page")
    assert urls == [
        "https://a.test/manifest.json",
        "https://b.test/manifest.json",
        "https://site.test/repo/index.min.json",
        "https://d.test/manifest.json",
    ]
    outcome = parse_html_directory(html, "https://site.test/page")
    assert outcome.kind == "html_directory"
    assert "https://a.test/manifest.json" in outcome.derived_urls


def test_extract_urls_from_text_reads_readme_links():
    text = "Repo: https://raw.githubusercontent.com/u/r/repo/index.min.json and https://x.test/manifest.json"
    assert extract_urls_from_text(text) == [
        "https://raw.githubusercontent.com/u/r/repo/index.min.json",
        "https://x.test/manifest.json",
    ]


def test_parse_payload_auto_detection():
    js = parse_payload(json.dumps({"scrapers": [{"id": "a", "name": "A", "filename": "a.js"}]}), "https://r/manifest.json")
    assert js.kind == "js_repo"

    st = parse_payload(json.dumps(STREMIO_MANIFEST), "https://a/manifest.json")
    assert st.kind == "stremio_manifest"

    an = parse_payload(json.dumps([{"pkg": "p.x", "name": "X", "apk": "x.apk", "sources": []}]), "https://r/index.min.json")
    assert an.kind == "aniyomi_index"

    with pytest.raises(ParseError):
        parse_payload("", "https://a/manifest.json")
    with pytest.raises(ParseError):
        parse_payload("{bad json", "https://a/manifest.json")
    with pytest.raises(ParseError):
        parse_payload("just some words with no links", "https://a/manifest.json")
