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
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlparse

from .normalize import normalize_title, season_key

LINK_TYPES = ("hls", "mp4", "dash", "webm", "embed", "youtube", "direct")
WEBVIEW_TYPES = ("embed", "youtube")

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


@dataclass
class LinkCandidate:
    source: str
    url: str
    quality: str = ""
    quality_rank: int = 0
    type: str = "direct"
    server: str = ""
    label: str = ""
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
    normalized = {
        "url": (request.get("url") or "").strip(),
        "title": normalize_title(request.get("title") or ""),
        "season": season_key(request.get("season")),
        "episode": float(request["episode"]) if request.get("episode") is not None else None,
        "source": (request.get("source") or "").strip().lower(),
        "providers": sorted(p.lower() for p in (request.get("providers") or [])),
        "preferred_quality": str(request.get("preferred_quality") or ""),
    }
    raw = json.dumps(normalized, sort_keys=True, ensure_ascii=False)
    return "res:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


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

    def _provider_order(self, request: dict[str, Any]) -> list[str]:
        requested = (request.get("source") or "").strip().lower()
        chosen = [p.strip().lower() for p in (request.get("providers") or []) if str(p).strip()]
        order: list[str] = []
        if requested and requested in self.providers:
            order.append(requested)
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
        target = {
            "url": url,
            "title": request.get("title"),
            "season": request.get("season"),
            "episode": request.get("episode"),
            "type": request.get("type") or request.get("media_type"),
            "media_type": request.get("media_type") or request.get("type"),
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
        now = self.clock()
        cache_key = build_cache_key(request)
        if self.db is not None:
            cached = self.db.get_resolver_cache(cache_key, now)
            if cached:
                cached["cached"] = True
                cached["expires_in"] = max(0, int(cached["expires_at"] - now))
                cached.pop("expires_at", None)
                cached["headers"] = sanitize_headers(cached.get("headers") or {})
                return cached

        attempts: list[dict[str, Any]] = []
        provider_order = self._provider_order(request)
        gathered: list[LinkCandidate] = []
        collected: list[tuple[str, list[LinkCandidate]]] = []

        if not (request.get("url") or request.get("title")):
            error = "either 'url' or 'title' is required"
            result = {"ok": False, "error": error, "attempts": attempts, "cached": False}
            if self.db is not None:
                self.db.add_resolve_log(request, attempts, False, error=error)
            return result

        primary = (request.get("source") or "").strip().lower() or (provider_order[0] if provider_order else None)

        for name in provider_order:
            candidates, failure = await self._collect(name, request)
            if failure:
                attempts.append(failure)
                continue
            collected.append((name, candidates))
            gathered.extend(candidates)

        chain = order_candidates(gathered, primary, request.get("preferred_quality"))

        chosen: LinkCandidate | None = None
        for candidate in chain:
            ok = bool(candidate.url.startswith(("http://", "https://")))
            reason = "" if ok else "invalid or unsupported URL scheme"
            if ok and self.validator is not None:
                try:
                    ok, reason = await self.validator(candidate)
                except Exception as exc:
                    ok, reason = False, f"validator error: {type(exc).__name__}: {str(exc)[:120]}"
            attempt = {
                "stage": "link",
                "provider": candidate.source,
                "quality": candidate.quality or None,
                "type": candidate.type,
                "server": candidate.server or None,
                "ok": ok,
            }
            if not ok:
                attempt["error"] = reason or "link failed"
                attempts.append(attempt)
                continue
            attempts.append(attempt)
            chosen = candidate
            break

        if chosen is None:
            error = "all sources and fallbacks failed"
            result = {"ok": False, "error": error, "attempts": attempts, "cached": False}
            if self.db is not None:
                self.db.add_resolve_log(request, attempts, False, error=error)
            return result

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
            "attempts": attempts,
            "expires_in": int(self.ttl),
            "cached": False,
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
