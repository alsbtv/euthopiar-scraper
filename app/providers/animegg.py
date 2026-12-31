"""AnimeGG production source (animegg.org)."""

from __future__ import annotations

import asyncio

import json
import re
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from selectolax.lexbor import LexborHTMLParser

from .base import BaseProvider
from .http import ProviderError

BASE_URL = "https://www.animegg.org"
_VIDEO_SOURCES = re.compile(r"var\s+videoSources\s*=\s*(\[.*?\])\s*;", re.S)
_JS_KEYS = re.compile(r"""(?<=[{,])\s*['"]?(\w+)['"]?\s*:""")
_NUMBER = re.compile(r"(\d+(?:\.\d+)?)")


def fix_js_json(raw: str) -> str:
    return _JS_KEYS.sub(lambda m: f' "{m.group(1)}":', raw)


class AnimeGGProvider(BaseProvider):
    key = "animegg"
    name = "AnimeGG"
    base_url = BASE_URL
    lang = "en"
    media_type = "anime"

    # ------------------------------------------------------------ parsing

    def _parse_results(self, tree: LexborHTMLParser, limit: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for node in tree.css(".mse"):
            title_node = node.css_first(".first h2") or node.css_first("h2")
            title = title_node.text(strip=True) if title_node else ""
            href = node.attributes.get("href") or ""
            img = node.css_first("img")
            poster = (img.attributes.get("src") or "") if img is not None else ""
            if not title or not href:
                continue
            ref = urlparse(urljoin(self.base_url + "/", href)).path
            items.append(self.media_item(ref, title, poster))
            if len(items) >= limit:
                break
        return items

    def _parse_popular(self, tree: LexborHTMLParser, limit: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for node in tree.css(".fea"):
            link = node.css_first(".rightpop a") or node.css_first("a")
            if link is None:
                continue
            title = link.text(strip=True)
            href = link.attributes.get("href") or ""
            img = node.css_first("img")
            poster = (img.attributes.get("src") or "") if img is not None else ""
            if not title or not href:
                continue
            ref = urlparse(urljoin(self.base_url + "/", href)).path
            items.append(self.media_item(ref, title, poster))
            if len(items) >= limit:
                break
        return items

    # ------------------------------------------------------------- discovery

    async def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        text, _ = await self._get(self.search_url("/search/", query))
        return self._parse_results(LexborHTMLParser(text), limit)

    async def popular(self, limit: int = 24) -> list[dict[str, Any]]:
        text, _ = await self._get(
            f"{self.base_url}/popular-series?sortBy=hits&sortDirection=DESC&ongoing&limit=50&start=0"
        )
        return self._parse_popular(LexborHTMLParser(text), limit)

    async def latest(self, limit: int = 24) -> list[dict[str, Any]]:
        text, _ = await self._get(
            f"{self.base_url}/popular-series?sortBy=createdAt&sortDirection=DESC&ongoing&limit=50&start=0"
        )
        return self._parse_popular(LexborHTMLParser(text), limit)

    # --------------------------------------------------------------- details

    def _ref_path(self, ref: str) -> str:
        ref = self.strip_id(ref)
        if ref.startswith("http"):
            ref = urlparse(ref).path
        return ref if ref.startswith("/") else "/" + ref

    async def details(self, ref: str) -> dict[str, Any]:
        path = self._ref_path(ref)
        url = self.base_url + path
        text, final_url = await self._get(url)
        tree = LexborHTMLParser(text)
        title_node = tree.css_first(".media-body h1") or tree.css_first("h1")
        title = title_node.text(strip=True) if title_node else ""
        if not title:
            title = path
        desc_node = tree.css_first(".ptext")
        description = desc_node.text(strip=True) if desc_node else ""
        genres = []
        for node in tree.css(".tagscat a"):
            g = node.text(strip=True)
            if g and g not in genres:
                genres.append(g)
        poster_node = tree.css_first(".media .media-object") or tree.css_first("img")
        poster = (poster_node.attributes.get("src") or "") if poster_node is not None else ""
        status = "unknown"
        for span in tree.css(".infoami span"):
            text_value = span.text(strip=True)
            if "Status" in text_value:
                status = text_value.split(":", 1)[-1].strip().lower()
        return {
            "id": self.make_id(path),
            "source": self.key,
            "source_name": self.name,
            "title": title,
            "description": description,
            "poster": poster,
            "genres": genres,
            "status": status,
            "year": None,
            "type": self.media_type,
            "url": final_url or url,
            "meta": {},
        }

    # -------------------------------------------------------------- episodes

    async def episodes(self, ref: str) -> list[dict[str, Any]]:
        path = self._ref_path(ref)
        text, _ = await self._get(self.base_url + path)
        tree = LexborHTMLParser(text)
        episodes: list[dict[str, Any]] = []
        for idx, node in enumerate(tree.css(".newmanga li div")):
            link = node.css_first(".anm_det_pop")
            if link is None:
                continue
            href = link.attributes.get("href") or ""
            if not href:
                continue
            number_node = link.css_first("strong")
            number_text = number_node.text(strip=True) if number_node is not None else ""
            match = _NUMBER.search(number_text or link.text(strip=True))
            number = float(match.group(1)) if match else float(idx + 1)
            title_node = node.css_first(".anititle")
            title = title_node.text(strip=True) if title_node is not None else ""
            ep_url = urljoin(self.base_url + "/", href)
            item = self.episode_item(self.make_id(ep_url), number, title=title or None, season=1)
            episodes.append(item)
        episodes.sort(key=lambda e: float(e.get("number") or 0))
        return episodes

    # ----------------------------------------------------------------- links

    async def links(self, episode_ref: str) -> list[dict[str, Any]]:
        ref = self.strip_id(episode_ref)
        if ref.startswith(self.key + ":"):
            ref = ref[len(self.key) + 1:]
        url = ref if ref.startswith("http") else self.base_url + self._ref_path(ref)
        text, final_url = await self._get(url)
        tree = LexborHTMLParser(text)
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for iframe in tree.css("iframe")[:4]:
            src = (iframe.attributes.get("src") or "").strip()
            if not src:
                continue
            embed_url = urljoin(final_url or url, src)
            try:
                embed_text, embed_final = await self._get(embed_url, headers={"Referer": final_url or url})
            except ProviderError:
                continue
            match = _VIDEO_SOURCES.search(embed_text)
            if not match:
                results.append(self.link(embed_url, quality="embed", server="AnimeGG", label="AnimeGG embed", headers={"Referer": final_url or url}, link_type="embed"))
                continue
            try:
                videos = json.loads(fix_js_json(match.group(1)))
            except ValueError:
                continue
            embed_host = urlparse(embed_final or embed_url).netloc
            for video in videos if isinstance(videos, list) else []:
                if not isinstance(video, dict):
                    continue
                file_url = str(video.get("file") or "").strip()
                if not file_url:
                    continue
                if not file_url.startswith("http"):
                    file_url = urljoin(embed_final or embed_url, file_url)
                if file_url in seen:
                    continue
                seen.add(file_url)
                quality = str(video.get("label") or "").strip()
                headers = {"Referer": f"https://{embed_host}/"} if embed_host else {}
                results.append(self.link(file_url, quality=quality, server="AnimeGG", headers=headers))
        if not results:
            raise ProviderError("animegg: no playable video sources found on the episode page")
        return results

    # -------------------------------------------------------------- subtitles

    async def _subtitle_pages(self, target: dict[str, Any]) -> list[tuple[str, str]]:
        """Scan the episode page, its embed players and the download page for subtitle files."""
        pages = await super()._subtitle_pages(target)
        if not pages:
            return []
        base, text = pages[0]
        tree = LexborHTMLParser(text)
        extras: list[str] = []
        for iframe in tree.css("iframe")[:2]:
            src = (iframe.attributes.get("src") or "").strip()
            if src:
                extras.append(urljoin(base, src))
        # AnimeGG exposes a download page per embed id (e.g. /download/25881/).
        download_ids = set(re.findall(r"/embed/(\d+)", base + " " + text))
        for embed_id in list(download_ids)[:1]:
            extras.append(f"{self.base_url}/download/{embed_id}/")
        for url in extras:
            try:
                extra_text, extra_final = await asyncio.wait_for(
                    self._get(url, headers={"Referer": base}), timeout=8.0
                )
            except (ProviderError, asyncio.TimeoutError):
                continue
            pages.append((extra_final or url, extra_text))
        return pages
