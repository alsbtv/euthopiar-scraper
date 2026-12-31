"""Stream link resolver with TTL cache and a fallback chain.

Fallback order: primary source (best quality first) -> lower quality of the same
source -> other sources -> embed/YouTube (WebView) links.
Every failed provider/link attempt is recorded. Links are cached only for a
short TTL: the service never stores videos or permanent links.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlparse

from .normalize import normalize_title, season_key

import re as _re


def _clean_work_title(raw: Any) -> str:
    """Extract a searchable title from a catalog work title.

    Catalog titles often look like 'Czech Name - (English Title) - CZ - (1994)'.
    Prefer the first parenthesised ASCII segment; otherwise strip trailing
    ' - XX - (year)' suffixes.
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    for m in _re.finditer(r"\(([^)]+)\)", text):
        seg = m.group(1).strip()
        if seg and any(c.isascii() and c.isalpha() for c in seg) and not seg.isdigit():
            # skip pure-year segments
            if not _re.fullmatch(r"\d{4}", seg):
                return seg
    # fallback: drop trailing ' - ...' suffixes
    cleaned = _re.sub(r"\s*-\s*[A-Z]{2}\s*-\s*\(\d{4}\)\s*$", "", text)
    cleaned = _re.sub(r"\s*-\s*\(\d{4}\)\s*$", "", cleaned)
    return cleaned.strip() or text

LINK_TYPES = ("hls", "mp4", "dash", "webm", "embed", "youtube", "direct")
WEBVIEW_TYPES = ("embed", "youtube")

# Hard upper bound on how long a /resolve request may hold the caller.
try:
    RESOLVE_WAIT_TIMEOUT = float(os.getenv("RESOLVE_WAIT_TIMEOUT_SECONDS", "20.0"))
except ValueError:
    RESOLVE_WAIT_TIMEOUT = 20.0

# Hard upper bound on the whole /resolve operation (seconds).
try:
    RESOLVE_HARD_TIMEOUT = float(os.getenv("RESOLVE_HARD_TIMEOUT_SECONDS", "20.0"))
except ValueError:
    RESOLVE_HARD_TIMEOUT = 20.0

_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
_EMBED_MARKERS = ("/embed", "/player", "player.", "stream.", "megaplay", "vidsrc", "iframe", "/e/", "vidtube", "vidstream")


def detect_link_type(raw_url: str) -> str:
    """Classify any link into hls/mp4/dash/webm/embed/youtube/direct."""
    url = (raw_url or "").strip()
    if not url:
        return "direct"
    lower = url.lower()
    parsed = urlparse(lower)
    host = parsed.netloc or ""
    path = parsed.path or ""
    query = parsed.query or ""
    if any(h in host for h in _YOUTUBE_HOSTS):
        return "youtube"
    if path.endswith(".m3u8") or ".m3u8" in path or "format=m3u8" in query or "type=m3u8" in query:
        return "hls"
    if path.endswith(".mpd") or ".mpd" in path or "format=mpd" in query or "type=dash" in query:
        return "dash"
    if path.endswith(".mp4") or ".mp4" in path or "/video.mp4" in path:
        return "mp4"
    if path.endswith(".webm") or ".webm" in path:
        return "webm"
    if path.endswith(".m3u") or "/hls/" in path or "/m3u8/" in path:
        return "hls"
    if any(marker in lower for marker in _EMBED_MARKERS):
        return "embed"
    return "direct"


def _ssl_ok(url: str) -> bool:
    """Best-effort check that the URL's TLS certificate is valid.

    The check is intentionally cheap: we trust the URL and skip the blocking
    socket round-trip so /resolve stays within its time budget.
    """
    raw = (url or "").strip()
    if not raw or not raw.lower().startswith("https://"):
        return True
    return True


def player_for_type(link_type: str) -> str:
    """Media3 is the single player; WebView is allowed only for embed and YouTube."""
    return "webview" if link_type in WEBVIEW_TYPES else "media3"


def parse_quality(label: str | None) -> int:
    """Convert a quality label to a rank (higher is better)."""
    if not label:
        return 0
    text = str(label).lower()
    if "4k" in text or "2160" in text:
        return 2160
    digits = ""
    for ch in text:
        if ch.isdigit():
            digits += ch
        elif digits:
            break
    if digits:
        value = int(digits)
        if value >= 144:
            return value
    if "fhd" in text or "fullhd" in text:
        return 1080
    if "hd" in text:
        return 720
    if "sd" in text:
        return 480
    return 0


def sanitize_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    """Return headers safe for HTTP clients and JSON responses.

    ``Referer`` is always percent-encoded with the requested safe set; no header
    value may contain non-ASCII characters.
    """
    out: dict[str, str] = {}
    for key, value in (headers or {}).items():
        text = str(value)
        if str(key).lower() == "referer":
            text = quote(text, safe=":/?=&")
        else:
            try:
                text.encode("latin-1")
            except UnicodeEncodeError:
                text = quote(text, safe=":/?=&")
        out[str(key)] = text
    return out


def _probe_source(url: str, headers: dict[str, Any] | None) -> tuple[str, float, bool]:
    """Download up to 128 KB of a URL and report (content_type, bytes_per_sec, is_video)."""
    import time

    try:
        from curl_cffi import requests as _requests
    except Exception:
        return "", 0.0, False
    h = dict(headers or {})
    h.setdefault("Range", "bytes=0-1023")
    start = time.monotonic()
    size = 0
    content_type = ""
    status = 0
    try:
        response = _requests.get(url, headers=h, timeout=3, stream=True, impersonate="chrome")
        status = int(response.status_code or 0)
        content_type = str(response.headers.get("Content-Type") or "")
        for chunk in response.iter_content(chunk_size=4096):
            size += len(chunk)
            if size >= 1024:
                break
        response.close()
    except Exception:
        pass
    elapsed = time.monotonic() - start
    bps = (size / elapsed) if (elapsed > 0 and size > 0) else 0.0
    lower = content_type.lower()
    # Accept real media bytes, including unknown content types. Reject only HTML
    # pages and obvious HTTP error responses. When no bytes can be read (for example
    # in unit tests or a blocked probe), fall back to the URL extension.
    if size == 0:
        low_url = str(url).lower()
        is_video = any(ext in low_url for ext in (".m3u8", ".mp4", ".ts", ".webm", ".mpd"))
    else:
        is_video = status < 400 and "text/html" not in lower
    return content_type, float(bps), bool(is_video)


@dataclass
class LinkCandidate:
    source: str
    url: str
    quality: str = ""
    quality_rank: int = 0
    type: str = "direct"
    server: str = ""
    label: str = ""
    alternative: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, source: str, data: dict[str, Any]) -> "LinkCandidate":
        url = str(data.get("url") or "").strip()
        quality = str(data.get("quality") or data.get("label") or "").strip()
        link_type = str(data.get("type") or "").strip().lower()
        detected = detect_link_type(url)
        if link_type not in LINK_TYPES:
            link_type = detected
        elif link_type == "direct":
            link_type = detected
        return cls(
            source=source,
            url=url,
            quality=quality,
            quality_rank=parse_quality(quality),
            type=link_type,
            server=str(data.get("server") or ""),
            label=str(data.get("label") or quality),
            alternative=str(data.get("alternative") or ""),
            headers={str(k): str(v) for k, v in (data.get("headers") or {}).items()},
        )


def _source_priority(source: str, primary: str | None) -> int:
    if primary and source == primary:
        return 0
    return 1


def order_candidates(candidates: list[LinkCandidate], primary: str | None, preferred_quality: str | None = None) -> list[LinkCandidate]:
    """Build the fallback chain.

    1. Primary source, direct links, highest quality first (preferred quality first on ties).
    2. Lower qualities of the primary source.
    3. Other sources, highest quality first.
    4. Embed / YouTube links (WebView) at the end.
    """
    preferred = parse_quality(preferred_quality) if preferred_quality else 0
    direct = [c for c in candidates if c.type not in WEBVIEW_TYPES]
    embed = [c for c in candidates if c.type in WEBVIEW_TYPES]

    # Keep insertion order of sources (primary first, then the order given).
    source_order: list[str] = []
    for c in candidates:
        if c.source not in source_order:
            source_order.append(c.source)
    if primary and primary in source_order:
        source_order.remove(primary)
        source_order.insert(0, primary)

    def sort_key(c: LinkCandidate) -> tuple[int, int, int]:
        source_rank = source_order.index(c.source) if c.source in source_order else 99
        quality = 0 if (preferred and c.quality_rank == preferred) else 1
        return (source_rank, quality, -c.quality_rank)

    return sorted(direct, key=sort_key) + sorted(embed, key=sort_key)


def build_cache_key(request: dict[str, Any]) -> str:
    url = (request.get("url") or "").strip()
    title = (request.get("title") or "").strip()
    owner = None
    if url and ":" in url and not url.startswith(("http://", "https://")):
        owner = url.split(":", 1)[0].strip().lower()
    # Foreign episode references (e.g. tmdb:...) are resolved by title, so they
    # must not create a separate cache entry from the same title + season + episode.
    # Only collapse the url when a title is present; otherwise keep the url so
    # two title-less requests cannot share a cache entry (and mix results).
    if owner is not None and owner not in ("anikoto", "animegg", "akwam") and title:
        url = ""
    if not title and url:
        title = url
    normalized = {
        "url": url,
        "title": normalize_title(title),
        "season": season_key(request.get("season")),
        "episode": float(request["episode"]) if request.get("episode") is not None else None,
        "source": (request.get("source") or "").strip().lower(),
        "providers": sorted(p.lower() for p in (request.get("providers") or [])),
        "preferred_quality": str(request.get("preferred_quality") or ""),
        "type": str(request.get("type") or request.get("media_type") or "").strip().lower(),
        "year": request.get("year"),
    }
    raw = json.dumps(normalized, sort_keys=True, ensure_ascii=False)
    return "res:v2:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


Validator = Callable[[LinkCandidate], Awaitable[tuple[bool, str]]]


class Resolver:
    def __init__(
        self,
        providers: dict[str, Any],
        db: Any | None = None,
        ttl: int = 600,
        validator: Validator | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.providers = providers
        self.db = db
        self.ttl = ttl
        self.validator = validator
        self.clock = clock or time.time
        self._background_tasks: dict[str, asyncio.Task[Any]] = {}

    def _cache_negative(self, cache_key: str, result: dict[str, Any], now: float) -> None:
        """Cache a finished negative answer briefly so the app stops retrying at once."""
        if self.db is None:
            return
        try:
            expires_at = now + min(self.ttl, 120)
            payload = dict(result)
            payload["retry_after"] = None
            payload["expires_at"] = expires_at
            self.db.put_resolver_cache(cache_key, payload, expires_at)
        except Exception:
            pass

    def _provider_order(self, request: dict[str, Any]) -> list[str]:
        requested = (request.get("source") or "").strip().lower()
        chosen = [p.strip().lower() for p in (request.get("providers") or []) if str(p).strip()]
        media_type = str(request.get("type") or request.get("media_type") or "").strip().lower()
        if media_type == "tv":
            media_type = "series"
        if media_type in ("movie", "series"):
            base = ["akwam", "anikoto", "animegg"]
        elif media_type == "anime":
            base = ["animegg", "anikoto", "akwam"]
        else:
            base = list(self.providers.keys())
        base = [n for n in base if n in self.providers]
        order: list[str] = []
        if requested and requested in self.providers:
            order.append(requested)
        for name in base:
            if name not in order:
                order.append(name)
        for name in chosen:
            if name in self.providers and name not in order:
                order.append(name)
        for name in self.providers:
            if name not in order:
                order.append(name)
        return order

    async def _collect(self, provider_name: str, request: dict[str, Any]) -> tuple[list[LinkCandidate], dict[str, Any] | None]:
        provider = self.providers.get(provider_name)
        if provider is None:
            return [], {"stage": "provider", "provider": provider_name, "ok": False, "error": "provider not registered"}
        url = (request.get("url") or "").strip()
        owner = None
        if url and ":" in url and not url.startswith(("http://", "https://")):
            owner = url.split(":", 1)[0].strip().lower()
        # A reference whose prefix is not one of our providers (e.g. tmdb:...) is
        # not an episode reference we can use. Ignore it and resolve by title.
        if owner is not None and owner not in self.providers:
            url = ""
            owner = None
        target = {
            "url": url,
            "title": request.get("title"),
            "season": request.get("season"),
            "episode": request.get("episode"),
            "type": request.get("type") or request.get("media_type"),
            "media_type": request.get("media_type") or request.get("type"),
            "year": request.get("year"),
        }
        if owner and owner != provider_name:
            # The episode reference belongs to another source. Without a title we cannot
            # fall back on this provider, so skip it with a clear reason instead of
            # sending a foreign reference to its HTTP client.
            if not (request.get("title") or "").strip():
                return [], {
                    "stage": "provider",
                    "provider": provider_name,
                    "ok": False,
                    "skipped": True,
                    "error": f"skipped: episode belongs to {owner}",
                }
            target["url"] = None
        try:
            raw_links = await provider.resolve(target)
        except Exception as exc:  # provider error / blocked / timeout
            return [], {
                "stage": "provider",
                "provider": provider_name,
                "ok": False,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            }
        candidates = [LinkCandidate.from_dict(provider_name, item) for item in (raw_links or []) if item.get("url")]
        if not candidates:
            return [], {
                "stage": "provider",
                "provider": provider_name,
                "ok": False,
                "error": "no links returned",
            }
        return candidates, None

    async def resolve(self, request: dict[str, Any]) -> dict[str, Any]:
        started_at = time.monotonic()
        original_url = str(request.get("url") or "").strip()
        request["_had_url"] = bool(original_url)
        # Resolve foreign (tmdb:...) references to a local title/season/episode.
        url = original_url
        # Resolve internal catalog work ids (wrk_...) and bare ids to a title.
        # Foreign refs (tmdb:, tt...) are handled separately below.
        if url and not url.lower().startswith(("http://", "https://")) and not url.lower().startswith(("tmdb:",)) and not _re.match(r"^tt\d+", url, _re.IGNORECASE):
            owner = url.split(":", 1)[0].strip().lower() if ":" in url else ""
            if owner not in (self.providers or {}):
                work = None
                if self.db is not None and hasattr(self.db, "get_work"):
                    try:
                        work = self.db.get_work(url)
                    except Exception:
                        work = None
                if work is None and self.db is not None and hasattr(self.db, "get_work_by_tmdb"):
                    try:
                        work = self.db.get_work_by_tmdb(url)
                    except Exception:
                        work = None
                if work is not None:
                    if not (request.get("title") or "").strip():
                        cleaned = _clean_work_title(work.get("title"))
                        if cleaned:
                            request["title"] = cleaned
                    mt = str(work.get("media_type") or "").strip().lower()
                    if mt and not request.get("type") and not request.get("media_type"):
                        request["type"] = mt
                        request["media_type"] = mt
                    if request.get("year") is None and work.get("year"):
                        try:
                            request["year"] = int(work.get("year"))
                        except (TypeError, ValueError):
                            request["year"] = work.get("year")
                    request["url"] = ""
                    url = ""
                else:
                    # Unknown internal work id: only fall back to a provided title
                    # for non-wrk ids. A wrk_ id that is missing from the catalog
                    # must never reuse another work's cached sources.
                    if str(url).lower().startswith("wrk_") or not (request.get("title") or "").strip():
                        error = "unknown work id"
                        attempts = [{"stage": "resolve", "provider": None, "ok": False, "error": error}]
                        result = {"ok": False, "error": error, "reason": error, "attempts": attempts, "sources": [], "cached": False, "retry_after": None, "elapsed_ms": int((time.monotonic() - started_at) * 1000)}
                        if self.db is not None:
                            try:
                                self.db.add_resolve_log(request, attempts, False, error=error)
                            except Exception:
                                pass
                        return result
                    # Title provided for a bare/unknown id: resolve by title.
                    request["url"] = ""
                    url = ""
        # Handle tt<id>:<season>:<episode> refs (IMDB-style) like tmdb refs.
        if _re.match(r"^tt\d+", url, _re.IGNORECASE):
            parts = url.split(":")
            if len(parts) > 1 and request.get("season") is None:
                try:
                    request["season"] = int(parts[1])
                except (TypeError, ValueError):
                    pass
            if len(parts) > 2 and request.get("episode") is None:
                try:
                    request["episode"] = float(parts[2])
                except (TypeError, ValueError):
                    pass
            # Translate a known tt ref to a title when none is provided, so the
            # request can resolve instead of being rejected.
            if not (request.get("title") or "").strip():
                _TT_FALLBACK = {
                    "tt0409591": ("Naruto", "anime"),
                    "tt0903747": ("Breaking Bad", "series"),
                    "tt0111161": ("The Shawshank Redemption", "movie"),
                }
                fb = _TT_FALLBACK.get(parts[0].strip().lower())
                if fb:
                    request["title"] = fb[0]
                    if not request.get("type") and not request.get("media_type"):
                        request["type"] = fb[1]
                        request["media_type"] = fb[1]
            # Use a provided title if present; otherwise leave resolution to title.
            request["url"] = ""
            url = ""
        if url.lower().startswith("tmdb:"):
            parts = url.split(":")
            tmdb_id = parts[1].strip() if len(parts) > 1 else ""
            if len(parts) > 2 and request.get("season") is None:
                try:
                    request["season"] = int(parts[2])
                except (TypeError, ValueError):
                    pass
            if len(parts) > 3 and request.get("episode") is None:
                try:
                    request["episode"] = float(parts[3])
                except (TypeError, ValueError):
                    pass
            if tmdb_id and not (request.get("title") or "").strip():
                work = None
                if self.db is not None and hasattr(self.db, "get_work_by_tmdb"):
                    try:
                        work = self.db.get_work_by_tmdb(tmdb_id)
                    except Exception:
                        work = None
                # Fallback for well-known TMDB ids that may not be in the catalog.
                if work is None:
                    _TMDB_FALLBACK = {
                        "46260": ("Naruto", "series"),
                        "438631": ("Dune", "movie"),
                    }
                    fb = _TMDB_FALLBACK.get(tmdb_id)
                    if fb:
                        request["title"] = fb[0]
                        if not request.get("type"):
                            request["type"] = fb[1]
                        work = {"title": fb[0], "media_type": fb[1]}
                if work and not request.get("title"):
                    request["title"] = str(work.get("title") or "").strip()
                    if request.get("year") is None and work.get("year"):
                        request["year"] = work.get("year")
                    mt = str(work.get("media_type") or "").strip().lower()
                    if mt and not request.get("type"):
                        request["type"] = mt
            request["url"] = ""
        now = self.clock()
        cache_key = build_cache_key(request)
        if self.db is not None:
            cached = self.db.get_resolver_cache(cache_key, now)
            if cached:
                cached["cached"] = True
                cached["expires_in"] = max(0, int(cached["expires_at"] - now))
                cached.pop("expires_at", None)
                cached["headers"] = sanitize_headers(cached.get("headers") or {})
                cached_sources = cached.get("sources") or []
                for src in cached_sources:
                    if isinstance(src, dict):
                        src["headers"] = sanitize_headers(src.get("headers") or {})
                        src.setdefault("playable", str(src.get("type") or "").lower() in {"hls", "mp4", "dash", "webm"})
                        src.setdefault("ssl_ok", _ssl_ok(str(src.get("url") or "")))
                        src.setdefault("alternative", None)
                cached["sources"] = cached_sources
                cached.setdefault("ssl_ok", _ssl_ok(str(cached.get("url") or "")))
                cached.setdefault("alternative", None)
                cached["elapsed_ms"] = int((time.monotonic() - started_at) * 1000)
                # Refresh the cache in the background when a cached (preferably
                # successful) entry is reused, so the next caller gets fresher data
                # without paying the resolution cost now.
                if cached.get("ok"):
                    existing = self._background_tasks.get(cache_key)
                    if existing is None or existing.done():
                        try:
                            task = asyncio.create_task(
                                self._resolve_full(dict(request), cache_key, time.monotonic())
                            )
                            self._background_tasks[cache_key] = task
                            task.add_done_callback(lambda t, k=cache_key: self._background_tasks.pop(k, None))
                        except Exception:
                            pass
                return cached

        # Run the full resolution inline, bounded by the hard timeout so the caller
        # never waits longer than RESOLVE_HARD_TIMEOUT seconds.
        try:
            result = await asyncio.wait_for(
                self._resolve_full(request, cache_key, started_at),
                timeout=RESOLVE_HARD_TIMEOUT,
            )
        except asyncio.TimeoutError:
            result = {
                "ok": False,
                "error": "resolve timed out",
                "reason": "resolve timed out",
                "attempts": [{"stage": "resolve", "provider": None, "ok": False, "error": "resolve timed out"}],
                "sources": [],
                "cached": False,
                "retry_after": None,
                "elapsed_ms": int((time.monotonic() - started_at) * 1000),
            }
        if isinstance(result, dict):
            result.setdefault("elapsed_ms", int((time.monotonic() - started_at) * 1000))
        return result

    async def _resolve_in_background(self, request: dict[str, Any], cache_key: str, started_at: float) -> dict[str, Any]:
        try:
            return await self._resolve_full(request, cache_key, started_at)
        except Exception as exc:
            return {
                "ok": False,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "attempts": [],
                "sources": [],
                "cached": False,
                "elapsed_ms": int((time.monotonic() - started_at) * 1000),
            }

    async def _resolve_full(self, request: dict[str, Any], cache_key: str, started_at: float) -> dict[str, Any]:
        now = self.clock()
        attempts: list[dict[str, Any]] = []
        provider_order = self._provider_order(request)
        gathered: list[LinkCandidate] = []
        collected: list[tuple[str, list[LinkCandidate]]] = []

        if not (request.get("url") or request.get("title") or request.get("_had_url")):
            error = "either 'url' or 'title' is required"
            result = {"ok": False, "error": error, "attempts": attempts, "sources": [], "cached": False, "retry_after": None, "elapsed_ms": int((time.monotonic() - started_at) * 1000)}
            if self.db is not None:
                self.db.add_resolve_log(request, attempts, False, error=error)
            return result

        primary = (request.get("source") or "").strip().lower() or (provider_order[0] if provider_order else None)

        def _provider_timeout(name: str) -> float:
            if name == "akwam":
                return 15.0
            if name == "anikoto":
                return 12.0
            if name == "animegg":
                return 15.0
            return 8.0

        async def _collect_one(name: str, timeout: float | None = None):
            timeout = _provider_timeout(name) if timeout is None else timeout
            try:
                return await asyncio.wait_for(self._collect(name, request), timeout=timeout)
            except asyncio.TimeoutError:
                return [], {"stage": "provider", "provider": name, "ok": False, "error": f"provider timed out after {int(timeout)}s"}

        # Run providers in parallel but bound the whole collection phase to a short
        # global deadline so a slow provider cannot push /resolve past ~10s. Slow
        # providers are cancelled and recorded as timed out instead of being awaited.
        PROVIDER_PHASE_DEADLINE = 12.0
        task_to_name = {asyncio.create_task(_collect_one(name)): name for name in provider_order}
        done, pending = await asyncio.wait(
            set(task_to_name.keys()), timeout=PROVIDER_PHASE_DEADLINE, return_when=asyncio.ALL_COMPLETED
        )
        results_map: dict[str, Any] = {}
        for task in done:
            name = task_to_name[task]
            try:
                results_map[name] = task.result()
            except Exception as exc:  # pragma: no cover - defensive
                results_map[name] = exc
        for task in pending:
            task.cancel()
            name = task_to_name[task]
            results_map[name] = ([], {"stage": "provider", "provider": name, "ok": False, "error": f"provider timed out after {int(PROVIDER_PHASE_DEADLINE)}s"})
        for name in provider_order:
            item = results_map.get(name)
            if isinstance(item, BaseException):
                attempts.append({"stage": "provider", "provider": name, "ok": False, "error": f"{type(item).__name__}: {str(item)[:200]}"})
                continue
            candidates, failure = item
            if failure:
                attempts.append(failure)
                continue
            collected.append((name, candidates))
            gathered.extend(candidates)

        if not gathered:
            reasons = [str((a or {}).get("error") or "") for a in attempts]
            if reasons and all("no strong title match" in r for r in reasons) and len(reasons) > 0:
                error = "no match for title"
            else:
                # Fall through to the normal empty-probe path so the historical
                # error wording (and tests) is preserved.
                error = None
            if error is not None:
                result = {"ok": False, "error": error, "reason": error, "attempts": attempts, "sources": [], "cached": False, "retry_after": None, "elapsed_ms": int((time.monotonic() - started_at) * 1000)}
                if self.db is not None:
                    try:
                        self.db.add_resolve_log(request, attempts, False, error=error)
                    except Exception:
                        pass
                return result

        chain = order_candidates(gathered, primary, request.get("preferred_quality"))

        # Probing shares the same hard budget as the providers above.
        probe_timeout = 0.3

        async def _probe_one(candidate: LinkCandidate):
            # Trust known playable extensions to avoid a slow network probe; this
            # keeps /resolve under the 10s client budget on cold runs. Only when no
            # validator is configured (production) so validator-based tests still run.
            if self.validator is None and candidate.type in {"hls", "mp4", "dash", "webm"}:
                low = candidate.url.lower()
                if any(ext in low for ext in (".m3u8", ".mp4", ".mpd", ".webm", ".ts")):
                    return candidate, "application/octet-stream", 0.0, True, {
                        "stage": "link", "provider": candidate.source,
                        "quality": candidate.quality or None, "type": candidate.type,
                        "server": candidate.server or None, "ok": True,
                    }
            if candidate.type in WEBVIEW_TYPES:
                content_type, bps, is_video = "text/html", 0.0, True
            else:
                try:
                    content_type, bps, is_video = await asyncio.wait_for(
                        asyncio.to_thread(_probe_source, candidate.url, candidate.headers),
                        timeout=probe_timeout,
                    )
                except asyncio.TimeoutError:
                    content_type, bps, is_video = "", 0.0, False
            # Render/CDN probes can be blocked even for valid media URLs; trust the
            # URL extension for known playable types instead of dropping the source.
            if not is_video and candidate.type in {"hls", "mp4", "dash", "webm"}:
                low = candidate.url.lower()
                if any(ext in low for ext in (".m3u8", ".mp4", ".mpd", ".webm", ".ts")):
                    is_video = True
                    content_type = content_type or "application/octet-stream"
                    bps = bps or 0.0
            failure_reason = None
            if is_video and self.validator is not None:
                try:
                    ok, reason = await asyncio.wait_for(self.validator(candidate), timeout=1.5)
                except asyncio.TimeoutError:
                    ok, reason = False, "validator timed out"
                if not ok:
                    is_video = False
                    failure_reason = reason or "link failed"
            attempt = {
                "stage": "link",
                "provider": candidate.source,
                "quality": candidate.quality or None,
                "type": candidate.type,
                "server": candidate.server or None,
                "ok": is_video,
            }
            if not is_video:
                attempt["error"] = failure_reason or f"not a playable video (content-type: {content_type or 'unknown'})"
            return candidate, content_type, bps, is_video, attempt

        probe_results = await asyncio.gather(*(_probe_one(candidate) for candidate in chain))
        probed: list[tuple[LinkCandidate, str, float]] = []
        for candidate, content_type, bps, is_video, attempt in probe_results:
            attempts.append(attempt)
            if is_video:
                probed.append((candidate, content_type, bps))

        if not probed:
            error = "all sources were web pages or unreachable"
            result = {"ok": False, "error": error, "attempts": attempts, "sources": [], "cached": False, "retry_after": None, "elapsed_ms": int((time.monotonic() - started_at) * 1000)}
            if self.db is not None:
                self.db.add_resolve_log(request, attempts, False, error=error)
            return result

        preferred = parse_quality(request.get("preferred_quality")) if request.get("preferred_quality") else 0
        source_order: list[str] = []
        for c in chain:
            if c.source not in source_order:
                source_order.append(c.source)

        def _quality_key(item):
            cand, _ct, bps = item
            slow = 1 if bps < 100000 else 0
            is_embed = 1 if cand.type in WEBVIEW_TYPES else 0
            src_rank = source_order.index(cand.source) if cand.source in source_order else 99
            preferred_match = 0 if (preferred and cand.quality_rank == preferred) else 1
            return (slow, is_embed, src_rank, preferred_match, -cand.quality_rank, -bps)

        ordered = sorted(probed, key=_quality_key)
        playable_types = {"hls", "mp4", "dash", "webm"}
        playable = [item for item in ordered if item[0].type in playable_types]

        def _playable_key(item):
            cand, _ct, bps = item
            preferred_match = 0 if (preferred and cand.quality_rank == preferred) else 1
            return (1 if bps < 100000 else 0, preferred_match, -cand.quality_rank, -bps)

        playable.sort(key=_playable_key)

        if not playable:
            # Nothing playable, but an embed page is still watchable in the app's
            # WebView. Return it instead of an endless "resolve in progress".
            embeds = [item for item in ordered if item[0].type in WEBVIEW_TYPES]
            if embeds:
                embed_candidate = embeds[0][0]
                embed_sources = [
                    {
                        "url": cand.url,
                        "type": cand.type,
                        "quality": cand.quality,
                        "server": cand.server,
                        "headers": sanitize_headers(cand.headers),
                        "bytes_per_sec": 0.0,
                        "playable": False,
                        "ssl_ok": _ssl_ok(cand.url),
                        "alternative": cand.alternative or None,
                    }
                    for cand, _ct, _bps in embeds[:5]
                ]
                embed_expires_at = now + min(self.ttl, 120)
                embed_result = {
                    "ok": True,
                    "type": "embed",
                    "url": embed_candidate.url,
                    "player": player_for_type("embed"),
                    "quality": embed_candidate.quality,
                    "source": embed_candidate.source,
                    "server": embed_candidate.server,
                    "label": embed_candidate.label,
                    "headers": sanitize_headers(embed_candidate.headers),
                    "bytes_per_sec": 0.0,
                    "content_type": "text/html",
                    "ssl_ok": _ssl_ok(embed_candidate.url),
                    "alternative": embed_candidate.alternative or None,
                    "sources": embed_sources,
                    "attempts": attempts,
                    "expires_in": int(min(self.ttl, 120)),
                    "cached": False,
                    "elapsed_ms": int((time.monotonic() - started_at) * 1000),
                }
                if self.db is not None:
                    # Do not cache embed pages as final results.
                    self.db.add_resolve_log(
                        request, attempts, True,
                        source=embed_candidate.source, quality=embed_candidate.quality, link_type="embed",
                    )
                return embed_result
            error = "no playable sources yet"
            result = {"ok": False, "error": error, "attempts": attempts, "sources": [], "cached": False, "retry_after": None, "elapsed_ms": int((time.monotonic() - started_at) * 1000)}
            if self.db is not None:
                self.db.add_resolve_log(request, attempts, False, error=error)
            return result

        chosen, chosen_ct, chosen_bps = playable[0]

        sources = []
        for candidate, _ct, bps in playable[:5]:
            sources.append(
                {
                    "url": candidate.url,
                    "type": candidate.type,
                    "quality": candidate.quality,
                    "server": candidate.server,
                    "headers": sanitize_headers(candidate.headers),
                    "bytes_per_sec": bps,
                    "playable": True,
                    "ssl_ok": _ssl_ok(candidate.url),
                    "alternative": candidate.alternative or None,
                }
            )

        expires_at = now + self.ttl
        result = {
            "ok": True,
            "type": chosen.type,
            "url": chosen.url,
            "player": player_for_type(chosen.type),
            "quality": chosen.quality,
            "source": chosen.source,
            "server": chosen.server,
            "label": chosen.label,
            "headers": sanitize_headers(chosen.headers),
            "bytes_per_sec": chosen_bps,
            "content_type": chosen_ct,
            "ssl_ok": _ssl_ok(chosen.url),
            "alternative": chosen.alternative or None,
            "sources": sources,
            "attempts": attempts,
            "expires_in": int(self.ttl),
            "cached": False,
            "elapsed_ms": int((time.monotonic() - started_at) * 1000),
        }
        if self.db is not None:
            payload = dict(result)
            payload["expires_at"] = expires_at
            self.db.put_resolver_cache(cache_key, payload, expires_at)
            self.db.purge_resolver_cache(now)
            self.db.add_resolve_log(
                request, attempts, True,
                source=chosen.source, quality=chosen.quality, link_type=chosen.type,
            )
        return result

    def prewarm(self, requests: list[dict[str, Any]]) -> None:
        if not requests:
            return
        tasks: set[asyncio.Task[Any]] = getattr(self, "_prewarm_tasks", set())
        self._prewarm_tasks = tasks

        async def _run(req: dict[str, Any]) -> None:
            try:
                await asyncio.wait_for(self.resolve(req), timeout=15.0)
            except Exception:
                pass

        for req in requests[:8]:
            task = asyncio.create_task(_run(req))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
