"""Anikoto production source (anikototv.bz)."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from selectolax.lexbor import LexborHTMLParser

from .base import BaseProvider, subtitle_lang_from_url
from .http import ProviderError

BASE_URL = "https://anikototv.bz"
_MEGAPLAY_ID_RE = re.compile(r"megaplay\.buzz/(?:videojs/)?stream/[^/]+/(\d+)/", re.IGNORECASE)
_MEGAPLAY_DATA_ID_RE = re.compile(r'data-id=["\'](\d+)["\']', re.IGNORECASE)
_TRACK_LANG = {"arabic": "ar", "english": "en", "french": "fr", "spanish": "es", "german": "de", "italian": "it", "portuguese": "pt", "russian": "ru", "turkish": "tr"}
_EP_SUFFIX = re.compile(r"/ep-(\d+(?:\.\d+)?)$", re.IGNORECASE)
_M3U8_RE = re.compile(r"""https?://[^"'\s\\]+\.m3u8[^"'\s\\]*""", re.IGNORECASE)


def _rc4_b64(key: str, text: str) -> str:
    state = list(range(256))
    j = 0
    key_bytes = key.encode("utf-8")
    for i in range(256):
        j = (j + state[i] + key_bytes[i % len(key_bytes)]) % 256
        state[i], state[j] = state[j], state[i]
    i = j = 0
    out = bytearray()
    for ch in text.encode("utf-8"):
        i = (i + 1) % 256
        j = (j + state[i]) % 256
        state[i], state[j] = state[j], state[i]
        out.append(ch ^ state[(state[i] + state[j]) % 256])
    return base64.urlsafe_b64encode(bytes(out)).decode("ascii").rstrip("=")


def _exchange(text: str, key1: str, key2: str) -> str:
    return "".join(key2[key1.index(ch)] if ch in key1 else ch for ch in text)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def vrf_encrypt(value: str) -> str:
    """Compute Anikoto's vrf token from an anime id or search keyword."""
    v = value
    v = _exchange(v, "AP6GeR8H0lwUz1", "UAz8Gwl10P6ReH")
    v = _rc4_b64("ItFKjuWokn4ZpB", v)
    v = _rc4_b64("fOyt97QWFB3", v)
    v = _exchange(v, "1majSlPQd2M5", "da1l2jSmP5QM")
    v = _exchange(v, "CPYvHj09Au3", "0jHA9CPYu3v")
    v = v[::-1]
    v = _rc4_b64("736y1uTJpBLUX", v)
    v = _b64(v)
    return quote(v, safe="")


class AnikotoProvider(BaseProvider):
    key = "anikoto"
    name = "Anikoto"
    base_url = BASE_URL
    lang = "en"
    media_type = "anime"

    # ------------------------------------------------------------ parsing

    def _parse_cards(self, tree: LexborHTMLParser, limit: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        nodes = tree.css("div.ani.items > div.item") or tree.css("div.item")
        for node in nodes:
            link = node.css_first("a.name") or node.css_first("a[href*='/watch/']")
            if link is None:
                continue
            href = urljoin(self.base_url + "/", (link.attributes.get("href") or "").lstrip("/"))
            if "/watch/" not in href:
                continue
            title = (link.text(strip=True) or "").strip()
            img = node.css_first("img")
            if not title and img is not None:
                title = (img.attributes.get("alt") or "").strip()
            poster = ""
            if img is not None:
                poster = (img.attributes.get("data-src") or img.attributes.get("src") or "").strip()
            ref = _EP_SUFFIX.sub("", urlparse(href).path).lstrip("/")
            if not title or not ref:
                continue
            items.append(self.media_item(ref, title, poster))
            if len(items) >= limit:
                break
        return items

    # ------------------------------------------------------------- discovery

    async def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        vrf = vrf_encrypt(query) if query else ""
        url = f"{self.base_url}/filter?keyword={quote(query)}&page=1&vrf={vrf}"
        text, _ = await self._get(url, headers={"Referer": self.base_url + "/"})
        return self._parse_cards(LexborHTMLParser(text), limit)

    async def popular(self, limit: int = 24) -> list[dict[str, Any]]:
        text, _ = await self._get(f"{self.base_url}/most-viewed/?page=1")
        return self._parse_cards(LexborHTMLParser(text), limit)

    async def latest(self, limit: int = 24) -> list[dict[str, Any]]:
        text, _ = await self._get(f"{self.base_url}/latest-updated/?page=1")
        return self._parse_cards(LexborHTMLParser(text), limit)

    # --------------------------------------------------------------- details

    def _anime_path(self, ref: str) -> str:
        ref = self.strip_id(ref)
        if ref.startswith("http"):
            ref = urlparse(ref).path
        ref = _EP_SUFFIX.sub("", ref.split("?")[0])
        return ref.lstrip("/")

    def _anime_id(self, tree: LexborHTMLParser) -> str:
        for selector in ("[data-id]", "#anime-id", "[data-tip]"):
            for node in tree.css(selector):
                value = (node.attributes.get("data-id") if "data-id" in selector else node.attributes.get("data-tip")) or ""
                value = value.strip()
                if value.isdigit():
                    return value
        raise ProviderError("anikoto: anime id not found on the details page")

    async def details(self, ref: str) -> dict[str, Any]:
        path = self._anime_path(ref)
        url = f"{self.base_url}/{path}"
        text, final_url = await self._get(url)
        tree = LexborHTMLParser(text)
        title_node = tree.css_first("h1.title") or tree.css_first("h2.title") or tree.css_first("h1")
        title = title_node.text(strip=True) if title_node else ""
        if not title:
            og = tree.css_first("meta[property='og:title']")
            title = (og.attributes.get("content") if og else "") or path
        desc_node = tree.css_first(".description") or tree.css_first(".synopsis") or tree.css_first("meta[name='description']")
        description = ""
        if desc_node is not None:
            description = (desc_node.attributes.get("content") if desc_node.tag == "meta" else desc_node.text(strip=True)) or ""
        genres = []
        for node in tree.css("a[href*='/genre/']"):
            g = node.text(strip=True)
            if g and g not in genres:
                genres.append(g)
        poster = ""
        og_image = tree.css_first("meta[property='og:image']")
        if og_image is not None:
            poster = og_image.attributes.get("content") or ""
        anime_id = self._anime_id(tree)
        return {
            "id": self.make_id(path),
            "source": self.key,
            "source_name": self.name,
            "title": title,
            "description": description,
            "poster": poster,
            "genres": genres,
            "status": "unknown",
            "year": None,
            "type": self.media_type,
            "url": final_url or url,
            "meta": {"anikoto_id": anime_id},
        }

    # -------------------------------------------------------------- episodes

    async def episodes(self, ref: str) -> list[dict[str, Any]]:
        path = self._anime_path(ref)
        detail_url = f"{self.base_url}/{path}"
        text, _ = await self._get(detail_url)
        tree = LexborHTMLParser(text)
        try:
            anime_id = self._anime_id(tree)
        except ProviderError:
            return []
        api_url = f"{self.base_url}/ajax/episode/list/{anime_id}?vrf={vrf_encrypt(anime_id)}"
        headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": detail_url,
            "X-Requested-With": "XMLHttpRequest",
        }
        payload = await self._get_json(api_url, headers=headers)
        html = payload.get("result") if isinstance(payload, dict) else ""
        if not html:
            return []
        ep_tree = LexborHTMLParser(html)
        episodes: list[dict[str, Any]] = []
        for node in ep_tree.css("div.episodes ul > li > a"):
            num_raw = node.attributes.get("data-num") or ""
            title = " ".join(node.text().split())
            try:
                number = float(num_raw)
            except ValueError:
                continue
            ep_ref = f"{path}/ep-{int(number) if number.is_integer() else number}"
            item = self.episode_item(ep_ref, number, title=title or None, season=1)
            item["filler"] = "filler" in (node.attributes.get("class") or "")
            episodes.append(item)
        episodes.sort(key=lambda e: float(e.get("number") or 0))
        return episodes

    # ----------------------------------------------------------------- links

    async def _resolve_megaplay(self, embed_url: str) -> list[dict[str, Any]]:
        """Resolve a megaplay.buzz embed page to a real m3u8/mp4 URL."""
        try:
            text, final_url = await self._get(embed_url, headers={"Referer": self.base_url + "/"})
        except ProviderError:
            return []
        match = _MEGAPLAY_DATA_ID_RE.search(text or "")
        if not match:
            match = re.search(r'data-id="(\d+)"', text or "")
        if not match:
            return []
        data_id = match.group(1)
        try:
            sources_text, _ = await self._get(
                f"https://megaplay.buzz/stream/getSources?id={data_id}",
                headers={"Referer": embed_url, "X-Requested-With": "XMLHttpRequest"},
            )
            src = json.loads(sources_text)
        except (ProviderError, ValueError, json.JSONDecodeError):
            return []
        file_url = None
        # Legacy plaintext shape (if present).
        sources = src.get("sources") if isinstance(src, dict) else None
        if isinstance(sources, dict):
            file_url = sources.get("file") or sources.get("url")
        elif isinstance(sources, list) and sources:
            file_url = sources[0].get("file") or sources[0].get("url")
        enc = src.get("enc") if isinstance(src, dict) else None
        if not file_url and enc:
            try:
                def _post() -> dict[str, Any]:
                    from curl_cffi import requests as _requests

                    response = _requests.post(
                        "https://enc-dec.app/api/dec-megaplay",
                        json={"text": enc},
                        timeout=30,
                        impersonate="chrome",
                    )
                    return response.json()

                dec = await asyncio.to_thread(_post)
                result = dec.get("result") if isinstance(dec, dict) else None
                if isinstance(result, dict):
                    file_url = result.get("file") or result.get("url")
                if not file_url and isinstance(dec, dict):
                    file_url = dec.get("file") or dec.get("url")
            except Exception:
                file_url = None
        if not file_url:
            return []
        link_type = "hls" if ".m3u8" in str(file_url).lower() else "mp4"
        return [
            self.link(
                str(file_url),
                quality="",
                server="MegaPlay",
                headers={"Referer": "https://megaplay.buzz/"},
                link_type=link_type,
            )
        ]

    async def links(self, episode_ref: str) -> list[dict[str, Any]]:
        ref = self.strip_id(episode_ref)
        if ref.startswith("http"):
            ref = urlparse(ref).path
        ref = ref.split("?")[0].lstrip("/")
        match = _EP_SUFFIX.search("/" + ref)
        if not match:
            raise ProviderError("anikoto: episode reference must end with /ep-<number>")
        ep_number = float(match.group(1))
        path = self._anime_path(ref)
        detail_url = f"{self.base_url}/{path}"
        text, _ = await self._get(detail_url)
        anime_id = self._anime_id(LexborHTMLParser(text))

        api_headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": detail_url,
            "X-Requested-With": "XMLHttpRequest",
        }
        payload = await self._get_json(
            f"{self.base_url}/ajax/episode/list/{anime_id}?vrf={vrf_encrypt(anime_id)}", headers=api_headers
        )
        ep_tree = LexborHTMLParser((payload or {}).get("result") or "")
        ids = ""
        for node in ep_tree.css("div.episodes ul > li > a"):
            try:
                if abs(float(node.attributes.get("data-num") or "nan") - ep_number) < 1e-6:
                    ids = node.attributes.get("data-ids") or ""
                    break
            except ValueError:
                continue
        if not ids:
            raise ProviderError(f"anikoto: episode {ep_number:g} not found in episode list")

        episode_url = f"{detail_url}/ep-{int(ep_number) if ep_number.is_integer() else ep_number}"
        server_headers = dict(api_headers, Referer=episode_url)
        servers_payload = await self._get_json(f"{self.base_url}/ajax/server/list?servers={ids}", headers=server_headers)
        server_tree = LexborHTMLParser((servers_payload or {}).get("result") or "")
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        pending_megaplay: list[tuple[str, str, str]] = []
        for type_node in server_tree.css("div.servers > div.type")[:2]:
            type_label = (type_node.attributes.get("data-type") or "sub").upper()
            for li in type_node.css("li")[:3]:
                if "download-icon" in (li.attributes.get("class") or ""):
                    continue
                link_id = (li.attributes.get("data-link-id") or "").strip()
                server_name = li.text(strip=True) or "Server"
                if not link_id:
                    continue
                try:
                    resolved = await self._get_json(
                        f"{self.base_url}/ajax/server?get={link_id}", headers=server_headers
                    )
                except ProviderError:
                    continue
                result = (resolved or {}).get("result") if isinstance(resolved, dict) else None
                embed_url = (result or {}).get("url") if isinstance(result, dict) else None
                if not embed_url or embed_url in seen:
                    continue
                seen.add(embed_url)
                quality = f"{type_label} {server_name}".strip()
                # Try to extract a direct HLS link; otherwise return the embed link (WebView player).
                if ".m3u8" in embed_url:
                    results.append(self.link(embed_url, quality=quality, server=server_name, headers={"Referer": self.base_url + "/"}, link_type="hls"))
                    continue
                if "megaplay" in embed_url.lower():
                    # Resolve all megaplay embeds in parallel in the background; no 10s cap.
                    pending_megaplay.append((embed_url, quality, server_name))
                    continue
                try:
                    embed_text, _ = await self._get(embed_url, headers={"Referer": self.base_url + "/"})
                    found = [u for u in _M3U8_RE.findall(embed_text) if u.startswith("http")]
                except ProviderError:
                    found = []
                if found:
                    results.append(self.link(found[0], quality=quality, server=server_name, headers={"Referer": self.base_url + "/"}, link_type="hls"))
                else:
                    results.append(self.link(embed_url, quality=quality, server=server_name, headers={"Referer": self.base_url + "/"}, link_type="embed"))

        if pending_megaplay:
            groups = await asyncio.gather(
                *(self._resolve_megaplay(url) for url, _, _ in pending_megaplay),
                return_exceptions=True,
            )
            for (url, quality, server_name), group in zip(pending_megaplay, groups):
                resolved_items = [] if isinstance(group, Exception) else (group or [])
                found_direct = False
                for item in resolved_items:
                    item["quality"] = quality
                    item["server"] = server_name
                    results.append(item)
                    found_direct = True
                if not found_direct:
                    results.append(self.link(url, quality=quality, server=server_name, headers={"Referer": self.base_url + "/"}, link_type="embed"))

        if not results:
            raise ProviderError("anikoto: no playable servers found for this episode")
        return results

    # -------------------------------------------------------------- subtitles

    async def subtitles(self, target: dict[str, Any]) -> list[dict[str, Any]]:
        """Resolve real subtitle tracks from the episode's player (MegaPlay getSources).

        Anikoto embeds episodes on megaplay.buzz; that player API returns the
        episode's .vtt tracks (Arabic, English, ...). If the player has no tracks,
        fall back to scanning the episode page for .vtt/.srt/.zip links.
        """
        tracks: list[dict[str, Any]] = []
        seen: set[str] = set()
        embed_urls: list[str] = []
        try:
            links = await self.resolve(target)
            embed_urls = [
                str(link.get("url") or "")
                for link in links
                if "megaplay" in str(link.get("url") or "").lower()
            ]
        except ProviderError:
            embed_urls = []
        # Prefer the subtitled version, then dubbed/best servers.
        embed_urls.sort(key=lambda u: 0 if "/sub" in u.lower() else 1)
        seen_ids: set[str] = set()
        for embed_url in embed_urls:
            match = _MEGAPLAY_ID_RE.search(embed_url)
            if not match or match.group(1) in seen_ids:
                continue
            seen_ids.add(match.group(1))
            if len(seen_ids) > 2:
                break
            try:
                payload = await self._get_json(
                    f"https://megaplay.buzz/stream/getSourcesNew?id={match.group(1)}",
                    headers={"Referer": embed_url, "X-Requested-With": "XMLHttpRequest"},
                )
            except ProviderError:
                continue
            for track in (payload or {}).get("tracks") or []:
                if not isinstance(track, dict):
                    continue
                track_kind = str(track.get("kind") or "").strip().lower()
                if track_kind and track_kind not in ("captions", "subtitles", "subtitle"):
                    continue
                if "thumbnail" in str(track.get("label") or "").lower():
                    continue
                file_url = str(track.get("file") or "").strip()
                if not file_url or file_url in seen:
                    continue
                if not file_url.startswith(("http://", "https://")):
                    continue
                if not re.search(r"\.(?:vtt|srt|ass)(?:\?|$)", file_url, re.IGNORECASE):
                    continue
                seen.add(file_url)
                label = str(track.get("label") or track.get("kind") or "Subtitle").strip()
                lang = _TRACK_LANG.get(label.lower()) or subtitle_lang_from_url(file_url)
                tracks.append(
                    {
                        "url": file_url,
                        "lang": lang,
                        "label": label,
                        "source": self.key,
                        "headers": {"Referer": "https://megaplay.buzz/"},
                    }
                )
        if tracks:
            return tracks
        return await super().subtitles(target)
