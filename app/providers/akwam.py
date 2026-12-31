"""Akwam (أكوام) production source (akwam.ss)."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlparse

from selectolax.lexbor import LexborHTMLParser

from ..normalize import parse_season_episode, strict_title_match
from .base import BaseProvider, extract_subtitle_links
from .http import ProviderError

BASE_URL = "https://akwam.ss"
_NUMBER = re.compile(r"(\d+(?:\.\d+)?)")


class AkwamProvider(BaseProvider):
    key = "akwam"
    name = "أكوام"
    base_url = BASE_URL
    lang = "ar"
    media_type = "movie"

    # ------------------------------------------------------------ parsing

    def _parse_cards(self, tree: LexborHTMLParser, limit: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        nodes = tree.css("div.col-lg-auto.col-md-4.col-6") or tree.css("div.entry-box")
        for node in nodes:
            link = node.css_first("h3.entry-title a") or node.css_first("a[href*='/movie/'], a[href*='/series/']")
            if link is None:
                continue
            title = link.text(strip=True)
            href = link.attributes.get("href") or ""
            if not title or not href:
                continue
            url = urljoin(self.base_url + "/", href)
            img = node.css_first("img")
            poster = ""
            if img is not None:
                poster = (img.attributes.get("data-src") or img.attributes.get("src") or "").strip()
                if poster.startswith("data:"):
                    poster = ""
            media_type = "series" if "/series/" in url else "movie" if "/movie/" in url else "movie"
            items.append(self.media_item(url, title, poster, media_type=media_type))
            if len(items) >= limit:
                break
        return items

    # ------------------------------------------------------------- discovery

    async def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Search akwam, paging past weak hits until a strong title match appears.

        akwam orders search results by date, so an old show can sit on page 4 or 5.
        """
        started = time.monotonic()
        matched: list[dict[str, Any]] = []
        rest: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _take(text: str) -> int:
            cards = self._parse_cards(LexborHTMLParser(text), 200)
            fresh = 0
            for card in cards:
                url = str(card.get("url") or "")
                if not url or url in seen:
                    continue
                seen.add(url)
                fresh += 1
                if strict_title_match(query, str(card.get("title") or "")):
                    matched.append(card)
                else:
                    rest.append(card)
            return fresh

        text, _ = await self._get(f"{self.base_url}/search?q={quote(query)}")
        _take(text)
        has_next = "page=2" in text
        page = 2
        # akwam orders search results by date, so an old show can sit on page 4 or 5.
        # Fetch the next pages in parallel to stay inside the provider timeout.
        while (not matched or len(seen) < limit) and has_next and page <= 4 and time.monotonic() - started < 8.0:
            batch = list(range(page, min(page + 3, 5)))
            pages = await asyncio.gather(
                *[self._get(f"{self.base_url}/search?q={quote(query)}&page={p}") for p in batch],
                return_exceptions=True,
            )
            last_text = ""
            for p, item in zip(batch, pages):
                if isinstance(item, BaseException) or not item:
                    continue
                page_text = item[0]
                last_text = page_text
                _take(page_text)
            page = batch[-1] + 1
            has_next = bool(last_text) and f"page={batch[-1] + 1}" in last_text
        combined = matched + rest
        return combined[:limit] if limit else combined

    async def popular(self, limit: int = 24) -> list[dict[str, Any]]:
        text, _ = await self._get(f"{self.base_url}/movies")
        return self._parse_cards(LexborHTMLParser(text), limit)

    async def latest(self, limit: int = 24) -> list[dict[str, Any]]:
        text, _ = await self._get(f"{self.base_url}/series")
        return self._parse_cards(LexborHTMLParser(text), limit)

    # --------------------------------------------------------------- details

    def _abs_ref(self, ref: str) -> str:
        ref = self.strip_id(ref)
        if ref.startswith("http"):
            return ref
        return urljoin(self.base_url + "/", ref.lstrip("/"))

    async def details(self, ref: str) -> dict[str, Any]:
        url = self._abs_ref(ref)
        text, final_url = await self._get(url)
        tree = LexborHTMLParser(text)
        title_node = tree.css_first("h1.entry-title") or tree.css_first("h1")
        title = title_node.text(strip=True) if title_node else url.rstrip("/").rsplit("/", 1)[-1]
        description = ""
        meta = tree.css_first("meta[name='description']")
        if meta is not None:
            description = (meta.attributes.get("content") or "").strip()
        genres: list[str] = []
        for node in tree.css("div.font-size-16.text-white a[href*='/genre/'], div.font-size-16.text-white a[href*='/category/']"):
            g = node.text(strip=True)
            if g and g not in genres:
                genres.append(g)
        poster = ""
        img = tree.css_first(".entry-image img") or tree.css_first("img")
        if img is not None:
            poster = (img.attributes.get("data-src") or img.attributes.get("src") or "").strip()
            if poster.startswith("data:"):
                poster = ""
        media_type = "series" if "/series/" in final_url else "movie"
        return {
            "id": self.make_id(final_url or url),
            "source": self.key,
            "source_name": self.name,
            "title": title,
            "description": description,
            "poster": poster,
            "genres": genres,
            "status": "unknown",
            "year": None,
            "type": media_type,
            "url": final_url or url,
            "meta": {},
        }

    # -------------------------------------------------------------- episodes

    async def episodes(self, ref: str) -> list[dict[str, Any]]:
        url = self._abs_ref(ref)
        text, _ = await self._get(url)
        tree = LexborHTMLParser(text)
        title_node = tree.css_first("h1.entry-title") or tree.css_first("h1")
        page_title = title_node.text(strip=True) if title_node is not None else ""
        season = parse_season_episode(page_title)[0] or 1
        episodes: list[dict[str, Any]] = []
        seen: set[str] = set()
        for link in tree.css("a[href*='/episode/']"):
            href = (link.attributes.get("href") or "").strip()
            if not href:
                continue
            ep_url = urljoin(url, href)
            # Strip query fragments that link checkers add; keep the canonical path only.
            ep_url = ep_url.split("?")[0]
            if ep_url in seen:
                continue
            seen.add(ep_url)
            name_node = link.css_first("h2")
            name = (name_node.text(strip=True) if name_node is not None else link.text(strip=True))
            caption_node = link.css_first("h2 span, .episode-number")
            caption = caption_node.text(strip=True) if caption_node is not None else ""
            numbers = _NUMBER.findall(caption) or _NUMBER.findall(name)
            number = float(numbers[-1]) if numbers else float(len(episodes) + 1)
            episodes.append(self.episode_item(ep_url, number, title=name or None, season=season))
        if episodes:
            episodes.sort(key=lambda e: float(e.get("number") or 0))
            return episodes
        # Movies: a single pseudo episode when a watch button exists.
        if tree.css_first("a.link-show") is not None:
            return [self.episode_item(url, 1.0, title="فيلم", season=season)]
        return []

    # ----------------------------------------------------------------- links

    async def links(self, episode_ref: str) -> list[dict[str, Any]]:
        episode_url = self._abs_ref(episode_ref)
        text, final_url = await self._get(episode_url)
        tree = LexborHTMLParser(text)
        show = tree.css_first("a.link-show")
        if show is None:
            raise ProviderError("akwam: no watch link found on the episode page")
        href = (show.attributes.get("href") or "").strip()
        if not href:
            raise ProviderError("akwam: empty watch link")
        watch_url = urljoin(final_url or episode_url, href)
        watch_html, _ = await self._get(watch_url, headers={"Referer": episode_url})
        watch_tree = LexborHTMLParser(watch_html)
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for source in watch_tree.css("source[src]"):
            src = (source.attributes.get("src") or "").strip().replace(" ", "%20")
            if not src:
                continue
            if not src.startswith("http"):
                src = urljoin(watch_url, src)
            if src in seen:
                continue
            seen.add(src)
            quality_raw = (
                source.attributes.get("size") or source.attributes.get("label") or source.attributes.get("res") or ""
            ).strip()
            quality = f"{quality_raw}p" if quality_raw.isdigit() else quality_raw
            results.append(
                self.link(
                    src,
                    quality=quality,
                    server="Akwam",
                    headers={"Referer": episode_url},
                )
            )
        if not results:
            raise ProviderError("akwam: no video sources found on the watch page")
        return results

    # -------------------------------------------------------------- subtitles

    async def _subtitle_pages(self, target: dict[str, Any]) -> list[tuple[str, str]]:
        """Scan the episode page, its watch page and download pages for subtitle files."""
        pages = await super()._subtitle_pages(target)
        if not pages:
            return []
        base, text = pages[0]
        tree = LexborHTMLParser(text)
        extras: list[str] = []
        show = tree.css_first("a.link-show")
        if show is not None and show.attributes.get("href"):
            extras.append(urljoin(base, (show.attributes.get("href") or "").strip()))
        for href in re.findall(r'href="(https://akwam\.ss/download/[^"]+)"', text):
            if href not in extras:
                extras.append(href)
        for url in extras[:2]:
            try:
                extra_text, extra_final = await asyncio.wait_for(
                    self._get(url, headers={"Referer": base}), timeout=8.0
                )
            except (ProviderError, asyncio.TimeoutError):
                continue
            pages.append((extra_final or url, extra_text))
        return pages
