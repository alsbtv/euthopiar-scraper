"""Base class for production sources (providers)."""

from __future__ import annotations

import asyncio
import difflib
import json
import re
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from ..normalize import (
    format_episode_label,
    normalize_title,
    parse_season_episode,
    season_key,
    strict_title_match,
)
from .http import HttpClient, ProviderBlocked, ProviderError, looks_blocked


_SUBTITLE_URL_RE = re.compile(
    r"""(?:https?:)?//[^\s"'<>\\]+?\.(?:vtt|srt|zip)(?:\?[^\s"'<>\\]*)?""",
    re.IGNORECASE,
)


def extract_subtitle_links(text: str, base_url: str) -> list[str]:
    """Extract absolute .vtt/.srt/.zip URLs from page HTML."""
    found: list[str] = []
    for match in _SUBTITLE_URL_RE.findall(text or ""):
        url = match.strip()
        if url.startswith("//"):
            url = "https:" + url
        url = urljoin(base_url, url)
        if url not in found:
            found.append(url)
    return found


def subtitle_lang_from_url(url: str) -> str:
    lower = url.lower()
    for code, markers in (
        ("ar", ("ara", "arabic", "ar-", "_ar", "عرب")),
        ("en", ("eng", "english", "en-", "_en")),
        ("fr", ("fre", "french", "fra")),
        ("es", ("spa", "spanish")),
    ):
        if any(marker in lower for marker in markers):
            return code
    return ""


class BaseProvider:
    key: str = ""
    name: str = ""
    base_url: str = ""
    lang: str = "en"
    media_type: str = "anime"

    def __init__(self, http: Any | None = None, timeout: float = 15.0, base_url: str | None = None):
        self._http = http or HttpClient(timeout=timeout)
        self.timeout = timeout
        if base_url:
            self.base_url = base_url.rstrip("/")

    # ------------------------------------------------------------- networking

    def _http_get(self, url: str, headers: dict[str, str] | None = None) -> tuple[int, str, str]:
        return self._http.get(url, headers=headers)

    async def _get(self, url: str, headers: dict[str, str] | None = None) -> tuple[str, str]:
        status, text, final_url = await asyncio.to_thread(self._http_get, url, headers)
        if looks_blocked(status, text):
            raise ProviderBlocked(f"{self.key}: blocked by anti-bot challenge (HTTP {status})")
        if status >= 400 or status == 0:
            raise ProviderError(f"{self.key}: HTTP {status} for {url}")
        return text, final_url

    async def _get_json(self, url: str, headers: dict[str, str] | None = None) -> Any:
        text, _ = await self._get(url, headers)
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ProviderError(f"{self.key}: invalid JSON from {url}") from exc

    # ----------------------------------------------------------------- urls

    def abs(self, ref: str | None) -> str:
        ref = (ref or "").strip()
        if not ref:
            return self.base_url
        if ref.startswith("http://") or ref.startswith("https://"):
            return ref
        return urljoin(self.base_url + "/", ref.lstrip("/"))

    def make_id(self, ref: str) -> str:
        return f"{self.key}:{ref}"

    def strip_id(self, ref: str) -> str:
        prefix = f"{self.key}:"
        return ref[len(prefix):] if ref.startswith(prefix) else ref

    def _ref_from_url(self, url: str) -> str:
        parsed = urlparse(url)
        return parsed.path if parsed.path else url

    # -------------------------------------------------------------- interface

    async def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def popular(self, limit: int = 24) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def latest(self, limit: int = 24) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def details(self, ref: str) -> dict[str, Any]:
        raise NotImplementedError

    async def episodes(self, ref: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def links(self, episode_ref: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    # --------------------------------------------------------------- helpers

    def media_item(self, ref: str, title: str, poster: str = "", description: str = "", media_type: str | None = None) -> dict[str, Any]:
        return {
            "id": self.make_id(ref),
            "source": self.key,
            "source_name": self.name,
            "title": title.strip(),
            "poster": poster,
            "description": description,
            "type": media_type or self.media_type,
            "url": self.abs(ref),
            "lang": self.lang,
        }

    def episode_item(self, episode_ref: str, number: float | None, title: str = "", season: int | None = None) -> dict[str, Any]:
        s = season_key(season)
        label = format_episode_label(s, number)
        return {
            "source": self.key,
            "number": number,
            "season": s,
            "title": title or f"Episode {label}",
            "label": label,
            "url": episode_ref if episode_ref.startswith(f"{self.key}:") else self.make_id(episode_ref),
            "source_url": self.abs(self.strip_id(episode_ref)) if episode_ref.startswith(f"{self.key}:") else self.abs(episode_ref),
        }

    def link(self, url: str, quality: str = "", server: str = "", headers: dict[str, str] | None = None, label: str | None = None, link_type: str | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "url": url,
            "quality": quality,
            "label": label or quality,
            "server": server or self.name,
            "headers": headers or {},
            "source": self.key,
        }
        if link_type:
            data["type"] = link_type
        return data

    async def resolve(self, target: dict[str, Any]) -> list[dict[str, Any]]:
        """Resolve provider links from an episode URL or from title/season/episode."""
        url = (target.get("url") or "").strip()
        if url and not url.startswith(("http://", "https://")):
            if url.startswith(f"{self.key}:"):
                url = self.strip_id(url)
            elif ":" in url:
                owner = url.split(":", 1)[0].strip().lower()
                if owner != self.key:
                    # Foreign / non-http reference: ignore it when a title is
                    # available so we can resolve by title instead of crashing.
                    if (target.get("title") or "").strip():
                        url = ""
                    else:
                        raise ProviderError(f"{self.key}: episode reference belongs to another source ({owner})")
            else:
                url = self.strip_id(url)
        if url:
            if not url.startswith(("http://", "https://")):
                url = self.abs(url)
            return await self.links(url)

        title = (target.get("title") or "").strip()
        if not title:
            raise ProviderError(f"{self.key}: no url or title given")
        episode = target.get("episode")
        season = target.get("season")
        if episode is None and (target.get("url") or "").strip():
            # Foreign episode reference with a title: fall back to title resolution.
            url = (target.get("url") or "").strip()
        if episode is None:
            parsed_season, parsed_episode = parse_season_episode(title)
            episode = parsed_episode
            if season is None:
                season = parsed_season
        search_title = title
        parsed_season, _ = parse_season_episode(title)
        if parsed_season is not None:
            search_title = title.split("الموسم")[0].split("Season")[0].strip() or title
        # Strict title matching: reject results that are a different work even when
        # their title is similar (e.g. Boruto for Naruto, or an unrelated film).
        requested_type = str(
            target.get("type") or target.get("media_type") or target.get("mediaType") or ""
        ).strip().lower()
        if requested_type == "tv":
            requested_type = "series"
        if not requested_type and getattr(self, "media_type", "") in ("anime",):
            requested_type = "anime"

        wanted = normalize_title(search_title)

        def _digits(value: str) -> list[str]:
            return re.findall(r"\d+", value or "")

        wanted_digits = _digits(wanted)

        def _match(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            strict = [
                r for r in rows
                if strict_title_match(search_title, str(r.get("title") or ""))
            ]
            if not strict:
                # Localised titles differ between the app catalogue and the provider
                # (e.g. Philosopher's Stone vs Sorcerer's Stone). Accept a near-identical
                # title of the same type, but never one whose numbers differ.
                fuzzy: list[tuple[float, dict[str, Any]]] = []
                for r in rows:
                    cand_title = str(r.get("title") or "")
                    ratio = difflib.SequenceMatcher(None, wanted, normalize_title(cand_title)).ratio()
                    if ratio < 0.8:
                        continue
                    if wanted_digits != _digits(normalize_title(cand_title)):
                        continue
                    if requested_type:
                        ctype = str(r.get("type") or r.get("media_type") or "").strip().lower().replace("tv", "series")
                        if ctype and ctype != requested_type:
                            continue
                    fuzzy.append((ratio, r))
                if fuzzy:
                    strict = [max(fuzzy, key=lambda pair: pair[0])[1]]
            if requested_type and strict:
                typed = [
                    r for r in strict
                    if str(r.get("type") or r.get("media_type") or "").strip().lower().replace("tv", "series") == requested_type
                ]
                if typed:
                    strict = typed
            # Prefer the candidate whose title carries the requested season, when
            # several season-specific entries exist (e.g. akwam lists each season
            # of a show as a separate series page).
            if season is not None and len(strict) > 1:
                season_matched = [
                    r for r in strict
                    if parse_season_episode(str(r.get("title") or ""))[0] == int(season)
                ]
                if season_matched:
                    strict = season_matched
            return strict

        results = await self.search(search_title, limit=10)
        if not results:
            raise ProviderError(f"{self.key}: no search results for '{search_title}'")
        matched = _match(results)
        if not matched:
            # Long titles with a localised subtitle often return nothing useful; try
            # the leading words of the title ("Harry Potter") with deeper paging.
            tokens = re.findall(r"[^\W_]+", search_title, flags=re.UNICODE)
            variants: list[str] = []
            for count in (2, 3):
                if len(tokens) >= count + 2:
                    candidate = " ".join(tokens[:count])
                    if candidate and candidate != search_title and candidate not in variants:
                        variants.append(candidate)
            for variant in variants:
                more = await self.search(variant, limit=200)
                if not more:
                    continue
                matched = _match(more)
                if matched:
                    break
        if not matched:
            raise ProviderError(f"{self.key}: no strong title match for '{search_title}'")
        best = max(
            matched,
            key=lambda r: difflib.SequenceMatcher(None, wanted, normalize_title(r["title"])).ratio(),
        )
        ref = self.strip_id(best["id"])
        # akwam movie pages carry the watch link directly: skip the extra episodes fetch.
        if self.key == "akwam" and str(best.get("type") or "").strip().lower() == "movie":
            return await self.links(str(best["id"]))
        eps = await self.episodes(ref)
        if not eps:
            raise ProviderError(f"{self.key}: no episodes for '{best['title']}'")
        chosen = None
        if episode is not None:
            for ep in eps:
                if ep.get("number") is not None and abs(float(ep["number"]) - float(episode)) < 1e-6:
                    if season is None or season_key(season) == season_key(ep.get("season")):
                        chosen = ep
                        break
        if chosen is None and episode is None:
            chosen = eps[0]
        if chosen is None:
            chosen = eps[0]
        return await self.links(self.strip_id(chosen["url"]))

    async def subtitles(self, target: dict[str, Any]) -> list[dict[str, Any]]:
        """Find external subtitle files (.vtt/.srt/.zip) linked inside the episode pages."""
        tracks: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            pages = await self._subtitle_pages(target)
        except ProviderError:
            pages = []
        for base, text in pages:
            for url in extract_subtitle_links(text, base):
                if url in seen:
                    continue
                seen.add(url)
                tracks.append({"url": url, "lang": subtitle_lang_from_url(url), "label": "Subtitle", "source": self.key})
        return tracks

    async def _subtitle_pages(self, target: dict[str, Any]) -> list[tuple[str, str]]:
        """Return (base_url, html) pages to scan for subtitle links."""
        url = (target.get("url") or "").strip()
        season = target.get("season")
        episode = target.get("episode")
        # Foreign / non-http references (tt:, tmdb:, wrk_, other providers) are
        # not usable as URLs; resolve them by title instead of building a bad URL.
        if url and not url.startswith(("http://", "https://")):
            if url.startswith(f"{self.key}:"):
                url = self.strip_id(url)
            elif ":" in url:
                owner = url.split(":", 1)[0].strip().lower()
                if owner != self.key:
                    url = ""
            else:
                url = self.strip_id(url)
        if not url:
            title = (target.get("title") or "").strip()
            if not title:
                return []
            found = await self.search(title, limit=5)
            if not found:
                return []
            ref = self.strip_id(found[0]["id"])
            episodes = await self.episodes(ref)
            if not episodes:
                return []
            chosen = None
            if episode is not None:
                for ep in episodes:
                    if ep.get("number") is not None and abs(float(ep["number"]) - float(episode)) < 1e-6:
                        if season is None or season_key(season) == season_key(ep.get("season")):
                            chosen = ep
                            break
            if chosen is None:
                chosen = episodes[0]
            url = chosen.get("url") or episodes[0]["url"]
            url = self.strip_id(url) if isinstance(url, str) and url.startswith(f"{self.key}:") else url
        if not url.startswith("http"):
            url = self.abs(url)
        text, final = await self._get(url)
        return [(final or url, text)]

    def search_url(self, path: str, query: str) -> str:
        sep = "&" if "?" in path else "?"
        return f"{self.abs(path)}{sep}q={quote(query)}"
