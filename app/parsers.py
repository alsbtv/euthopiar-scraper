"""Parsers for every supported source format.

Supported inputs:
  * Stremio / Nuvio addon manifest (``manifest.json``)
  * Euthopiar / Nuvio JS plugin repository manifest (``{"scrapers": [...]}``)
  * Aniyomi extension repository index (``index.min.json``)
  * Stremio directory CSV / JSON catalogs
  * HTML pages and README files that list manifest URLs

No URL is ever invented: derived URLs come only from fetched documents.
"""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from .models import ParseOutcome, ParsedItem

URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]{}|\\^`]+", re.IGNORECASE)
STREMIO_RE = re.compile(r"stremio://[^\s\"'<>()\[\]{}|\\^`]+", re.IGNORECASE)

DIRECTORY_KINDS = {"stremio_csv", "html_directory", "link_list", "stremio_catalog"}

MANIFEST_SUFFIXES = ("/manifest.json", "/index.min.json", "/index.json")
SKIP_HOSTS = {
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "example.com",
    "www.example.com",
}
SKIP_PATH_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico", ".gif", ".css", ".map",
    ".zip", ".apk", ".aar", ".jar", ".mp4", ".mkv",
)


class ParseError(ValueError):
    """Raised when a payload has an unknown or invalid shape."""


def _clean_url(url: str) -> str:
    url = url.strip().strip("<>\"'`")
    url = url.rstrip(".,;:")
    return url


def normalize_manifest_url(url: str) -> str:
    url = _clean_url(url)
    if url.lower().startswith("stremio://"):
        url = "https://" + url[len("stremio://"):]
    return url


def _is_candidate_url(url: str) -> bool:
    url = normalize_manifest_url(url)
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if parsed.hostname in SKIP_HOSTS:
        return False
    path = parsed.path.lower()
    if path.endswith(SKIP_PATH_SUFFIXES):
        return False
    return path.endswith(MANIFEST_SUFFIXES)


def _extract_urls_from_text(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in URL_RE.findall(text) + STREMIO_RE.findall(text):
        url = normalize_manifest_url(match)
        if not _is_candidate_url(url):
            continue
        if url not in seen:
            seen.add(url)
            found.append(url)
    return found


def extract_urls_from_html(html: str, base_url: str) -> list[str]:
    """Extract candidate manifest/index URLs from an HTML page with selectolax."""
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        if not raw:
            return
        raw = _clean_url(raw)
        candidates = []
        if raw.lower().startswith("stremio://"):
            candidates.append(normalize_manifest_url(raw))
        elif raw.startswith(("http://", "https://", "/")):
            candidates.append(urljoin(base_url, raw))
        for url in candidates:
            if not _is_candidate_url(url):
                continue
            if url not in seen:
                seen.add(url)
                found.append(url)

    tree = HTMLParser(html)
    for node in tree.css("a[href]"):
        add(node.attributes.get("href", ""))
    for node in tree.css("[data-url], [data-manifest], [data-href]"):
        for attr in ("data-url", "data-manifest", "data-href"):
            add(node.attributes.get(attr, ""))
    for url in _extract_urls_from_text(html):
        add(url)
    return found


def extract_urls_from_text(text: str, base_url: str = "") -> list[str]:
    """Extract candidate URLs from README / markdown / plain text."""
    found: list[str] = []
    seen: set[str] = set()
    for url in _extract_urls_from_text(text):
        if url not in seen:
            seen.add(url)
            found.append(url)
    return found


# ---------------------------------------------------------------------------
# Stremio / Nuvio addon manifest
# ---------------------------------------------------------------------------

def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _parse_resources(raw: dict[str, Any], default_types: list[str], default_prefixes: list[str]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for resource in _as_list(raw.get("resources")):
        if isinstance(resource, str):
            name = resource.strip()
            if name:
                result.append({"name": name, "types": list(default_types), "idPrefixes": list(default_prefixes)})
        elif isinstance(resource, dict):
            name = str(resource.get("name") or "").strip()
            if not name:
                continue
            types = [str(t) for t in _as_list(resource.get("types"))] or list(default_types)
            prefixes = [str(p) for p in _as_list(resource.get("idPrefixes"))] or list(default_prefixes)
            result.append({"name": name, "types": types, "idPrefixes": prefixes})
    return result


def _parse_catalogs(raw: dict[str, Any]) -> list[dict[str, Any]]:
    catalogs: list[dict[str, Any]] = []
    for catalog in _as_list(raw.get("catalogs")):
        if not isinstance(catalog, dict):
            continue
        cid = str(catalog.get("id") or "").strip()
        ctype = str(catalog.get("type") or "").strip()
        if not cid or not ctype:
            continue
        extras: list[dict[str, Any]] = []
        for extra in _as_list(catalog.get("extra")):
            if not isinstance(extra, dict):
                continue
            ename = str(extra.get("name") or "").strip()
            if not ename:
                continue
            item: dict[str, Any] = {
                "name": ename,
                "isRequired": bool(extra.get("isRequired", False)),
            }
            options = [str(o) for o in _as_list(extra.get("options"))]
            if options:
                item["options"] = options
            if isinstance(extra.get("optionsLimit"), int):
                item["optionsLimit"] = extra["optionsLimit"]
            extras.append(item)
        if not extras:
            required = {str(x) for x in _as_list(catalog.get("extraRequired"))}
            for ename in _as_list(catalog.get("extraSupported")):
                extras.append({"name": str(ename), "isRequired": str(ename) in required})
        catalogs.append(
            {
                "type": ctype,
                "id": cid,
                "name": str(catalog.get("name") or cid),
                "extra": extras,
            }
        )
    return catalogs


def parse_stremio_manifest(payload: dict[str, Any], url: str) -> ParsedItem:
    if not isinstance(payload, dict):
        raise ParseError("manifest payload is not a JSON object")
    addon_id = str(payload.get("id") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not addon_id or not name:
        raise ParseError("manifest is missing required field 'id' or 'name'")

    types = [str(t) for t in _as_list(payload.get("types"))]
    id_prefixes = [str(p) for p in _as_list(payload.get("idPrefixes"))]
    resources = _parse_resources(payload, types, id_prefixes)
    catalogs = _parse_catalogs(payload)
    hints = payload.get("behaviorHints") if isinstance(payload.get("behaviorHints"), dict) else {}
    stream_resources = [r for r in resources if str(r.get("name", "")).lower() in ("stream", "torrent", "p2p")]
    viewing_sources = [
        {
            "type": "resource",
            "name": r["name"],
            "types": r["types"],
            "idPrefixes": r["idPrefixes"],
            "url": url,
        }
        for r in stream_resources
    ]
    subtitle_resources = [r for r in resources if str(r.get("name", "")).lower() in ("subtitles", "subtitle")]
    logo = str(payload.get("logo") or payload.get("icon") or "").strip()
    return ParsedItem(
        kind="stremio",
        addon_id=addon_id,
        name=name,
        description=str(payload.get("description") or "").strip(),
        version=str(payload.get("version") or "1.0.0"),
        author=str(payload.get("author") or "").strip(),
        logo=logo,
        homepage=url,
        types=types,
        catalogs=catalogs,
        sources=viewing_sources,
        resources=resources,
        stream_support=bool(stream_resources),
        meta={
            "types": types,
            "idPrefixes": id_prefixes,
            "behaviorHints": hints,
            "hasSubtitles": bool(subtitle_resources),
            "hasCatalog": bool(catalogs),
            "resourceNames": [r["name"] for r in resources],
            "manifestUrl": url,
        },
        raw=payload,
    )


# ---------------------------------------------------------------------------
# Euthopiar / Nuvio JS plugin repository manifest
# ---------------------------------------------------------------------------

def _resolve_relative(url: str, filename: str) -> str:
    if not filename:
        return ""
    if filename.startswith(("http://", "https://")):
        return filename
    base = url.split("?", 1)[0].rsplit("/", 1)[0]
    return urljoin(base + "/", filename)


def parse_js_repo(payload: Any, url: str) -> ParseOutcome:
    scrapers: list[Any]
    repo_meta: dict[str, Any] = {}
    if isinstance(payload, dict):
        scrapers = _as_list(payload.get("scrapers"))
        if not scrapers and isinstance(payload.get("plugins"), list):
            scrapers = payload["plugins"]
        repo_meta = {k: payload.get(k) for k in ("name", "version", "description", "author")}
    elif isinstance(payload, list):
        scrapers = payload
    else:
        raise ParseError("JS repository payload is not an object or list")

    if not scrapers:
        raise ParseError("JS repository manifest has no 'scrapers' list")

    items: list[ParsedItem] = []
    errors: list[str] = []
    for index, scraper in enumerate(scrapers):
        if not isinstance(scraper, dict):
            errors.append(f"scraper[{index}] is not an object")
            continue
        sid = str(scraper.get("id") or "").strip()
        sname = str(scraper.get("name") or sid or "").strip()
        if not sid or not sname:
            errors.append(f"scraper[{index}] is missing id or name")
            continue
        filename = str(scraper.get("filename") or scraper.get("file") or scraper.get("script") or "").strip()
        full_url = _resolve_relative(url, filename)
        supported_types = [str(t) for t in _as_list(scraper.get("supportedTypes"))] or ["movie", "tv"]
        formats = [str(f) for f in _as_list(scraper.get("formats"))]
        languages = [str(l) for l in _as_list(scraper.get("contentLanguage"))]
        lower_key = f"{sid} {sname} {filename}".lower()
        is_extractor = "extractor" in lower_key or "extract" in lower_key
        kind = "extractor" if is_extractor else "js_scraper"
        items.append(
            ParsedItem(
                kind=kind,
                addon_id=sid,
                name=sname,
                description=str(scraper.get("description") or "").strip(),
                version=str(scraper.get("version") or "1.0.0"),
                author=str(scraper.get("author") or repo_meta.get("author") or "").strip(),
                logo=str(scraper.get("logo") or "").strip(),
                homepage=url,
                types=supported_types,
                sources=[
                    {
                        "type": "scraper",
                        "name": sname,
                        "filename": full_url or filename,
                        "formats": formats,
                        "supportedTypes": supported_types,
                        "contentLanguage": languages,
                    }
                ],
                resources=[],
                stream_support=True,
                filename=full_url or filename,
                lang=",".join(languages),
                meta={
                    "supportedTypes": supported_types,
                    "formats": formats,
                    "hasSettings": bool(scraper.get("hasSettings", False)),
                    "enabled": bool(scraper.get("enabled", True)),
                    "contentLanguage": languages,
                    "repository": repo_meta,
                    "manifestUrl": url,
                },
                raw=scraper,
            )
        )
    if not items and errors:
        raise ParseError("; ".join(errors[:3]))
    return ParseOutcome(kind="js_repo", items=items, errors=errors)


# ---------------------------------------------------------------------------
# Aniyomi extension repository index
# ---------------------------------------------------------------------------

def parse_aniyomi_index(payload: Any, url: str) -> ParseOutcome:
    if not isinstance(payload, list):
        raise ParseError("Aniyomi index is not a JSON list")
    items: list[ParsedItem] = []
    errors: list[str] = []
    for index, ext in enumerate(payload):
        if not isinstance(ext, dict):
            errors.append(f"extension[{index}] is not an object")
            continue
        pkg = str(ext.get("pkg") or ext.get("package") or "").strip()
        name = str(ext.get("name") or pkg or "").strip()
        if not pkg or not name:
            errors.append(f"extension[{index}] is missing pkg or name")
            continue
        raw_sources = _as_list(ext.get("sources"))
        sources: list[dict[str, Any]] = []
        for source in raw_sources:
            if not isinstance(source, dict):
                continue
            sources.append(
                {
                    "type": "aniyomi_source",
                    "name": str(source.get("name") or "").strip(),
                    "lang": str(source.get("lang") or ext.get("lang") or "").strip(),
                    "id": str(source.get("id") or ""),
                    "baseUrl": str(source.get("baseUrl") or ""),
                }
            )
        lang = str(ext.get("lang") or "").strip()
        items.append(
            ParsedItem(
                kind="aniyomi",
                addon_id=pkg,
                name=name,
                description=f"Aniyomi extension with {len(sources)} source(s)",
                version=str(ext.get("version") or ""),
                logo="",
                homepage=url,
                types=["anime"],
                sources=sources,
                stream_support=bool(sources),
                filename=str(ext.get("apk") or ""),
                lang=lang,
                meta={
                    "pkg": pkg,
                    "apk": str(ext.get("apk") or ""),
                    "code": ext.get("code"),
                    "lang": lang,
                    "nsfw": bool(ext.get("nsfw", 0)),
                    "torrent": bool(ext.get("torrent", 0)),
                    "indexUrl": url,
                },
                raw=ext,
            )
        )
    if not items and errors:
        raise ParseError("; ".join(errors[:3]))
    return ParseOutcome(kind="aniyomi_index", items=items, errors=errors)


# ---------------------------------------------------------------------------
# Discovery formats
# ---------------------------------------------------------------------------

def parse_stremio_csv(text: str) -> ParseOutcome:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ParseError("CSV has no header")
    fieldnames = [f.strip() for f in reader.fieldnames if f]
    url_field = next(
        (f for f in ("manifest_url", "manifestUrl", "manifest", "url", "install_url") if f in fieldnames),
        None,
    )
    if not url_field:
        raise ParseError(f"CSV has no manifest URL column (found: {fieldnames[:6]})")
    urls: list[str] = []
    seen: set[str] = set()
    for row in reader:
        raw = (row.get(url_field) or "").strip()
        if not raw:
            continue
        url = normalize_manifest_url(raw)
        if _is_candidate_url(url) and url not in seen:
            seen.add(url)
            urls.append(url)
    return ParseOutcome(kind="stremio_csv", derived_urls=urls)


def parse_stremio_catalog(payload: Any) -> ParseOutcome:
    urls: list[str] = []
    seen: set[str] = set()

    def consider(value: Any) -> None:
        if isinstance(value, str):
            url = normalize_manifest_url(value)
            if _is_candidate_url(url) and url not in seen:
                seen.add(url)
                urls.append(url)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("manifestUrl", "manifest_url", "manifest", "transportUrl", "url", "installUrl", "endpoint"):
                consider(node.get(key))
            for key in ("addons", "items", "results", "data", "list"):
                if isinstance(node.get(key), (list, dict)):
                    walk(node[key])
        elif isinstance(node, list):
            for entry in node:
                if isinstance(entry, str):
                    consider(entry)
                else:
                    walk(entry)

    walk(payload)
    return ParseOutcome(kind="stremio_catalog", derived_urls=urls)


def parse_html_directory(html: str, url: str) -> ParseOutcome:
    return ParseOutcome(kind="html_directory", derived_urls=extract_urls_from_html(html, url))


def parse_plain_text(text: str, url: str) -> ParseOutcome:
    return ParseOutcome(kind="link_list", derived_urls=extract_urls_from_text(text, url))


# ---------------------------------------------------------------------------
# Auto detection
# ---------------------------------------------------------------------------

def parse_payload(text: str, url: str, content_type: str = "", hint_kind: str | None = None) -> ParseOutcome:
    """Detect the payload format and parse it.

    Returns a ParseOutcome. Directory formats fill ``derived_urls``; addon
    formats fill ``items``. Raises ParseError when nothing can be parsed.
    """
    if not text or not text.strip():
        raise ParseError("empty response body")

    stripped = text.lstrip("\ufeff \t\r\n")
    hint = (hint_kind or "").lower()

    if stripped.startswith("{") or stripped.startswith("["):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ParseError(f"invalid JSON: {exc.msg}") from exc

        if isinstance(payload, dict):
            if isinstance(payload.get("scrapers"), list) or isinstance(payload.get("plugins"), list):
                return parse_js_repo(payload, url)
            if any(k in payload for k in ("manifestUrl", "manifest_url")) and isinstance(
                payload.get("addons"), list
            ):
                return parse_stremio_catalog(payload)
            if "id" in payload and any(k in payload for k in ("resources", "catalogs", "types", "name")):
                return ParseOutcome(kind="stremio_manifest", items=[parse_stremio_manifest(payload, url)])
            if isinstance(payload.get("addons"), list):
                return parse_stremio_catalog(payload)
            raise ParseError("unrecognized JSON object shape")

        # JSON list
        if payload and all(isinstance(x, dict) for x in payload[:5]):
            first = payload[0]
            if "pkg" in first and ("apk" in first or "sources" in first or "name" in first):
                return parse_aniyomi_index(payload, url)
            if any(k in first for k in ("manifestUrl", "manifest_url", "manifest")):
                return parse_stremio_catalog(payload)
            if "scrapers" in first:
                # list of repos? treat as JS repo if has id/name/filename
                if "filename" in first:
                    return parse_js_repo(payload, url)
            if "id" in first and any(k in first for k in ("resources", "catalogs")):
                # JSON list of manifests (uncommon)
                items = []
                errors = []
                for i, entry in enumerate(payload):
                    try:
                        items.append(parse_stremio_manifest(entry, url))
                    except ParseError as exc:
                        errors.append(f"[{i}] {exc}")
                if items:
                    return ParseOutcome(kind="stremio_manifest", items=items, errors=errors)
        return parse_stremio_catalog(payload)

    if hint in ("stremio_csv",) or (
        stripped.lower().startswith("id,")
        or ("," in stripped.splitlines()[0] and "manifest_url" in stripped.splitlines()[0].lower())
    ):
        return parse_stremio_csv(stripped)

    lower = stripped[:400].lower()
    if "<html" in lower or "<!doctype html" in lower or "<a " in stripped[:5000].lower():
        return parse_html_directory(stripped, url)

    # README / plain text listing links
    urls = extract_urls_from_text(stripped, url)
    if urls:
        return ParseOutcome(kind="link_list", derived_urls=urls)
    raise ParseError("unrecognized payload format (no JSON, CSV, HTML or URLs)")
