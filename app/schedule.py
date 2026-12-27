"""Airing schedule service: AniList public API first, provider latest releases as fallback."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from .config import Settings

Transport = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]

ANILIST_URL = "https://graphql.anilist.co"
ANILIST_QUERY = """
query ($from: Int, $to: Int) {
  Page(perPage: 50) {
    airingSchedules(airingAt_greater: $from, airingAt_lesser: $to, sort: TIME) {
      airingAt
      episode
      media {
        id
        title { romaji english native }
        coverImage { large }
        siteUrl
      }
    }
  }
}
"""


class ScheduleService:
    def __init__(
        self,
        settings: Settings,
        providers: dict[str, Any] | None = None,
        transport: Transport | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.settings = settings
        self.providers = providers or {}
        self._transport = transport
        self.clock = clock or time.time
        self._cache: dict[int, tuple[float, dict[str, Any]]] = {}

    async def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            return await self._transport(endpoint, "", payload)

        def _send() -> dict[str, Any]:
            from curl_cffi import requests

            response = requests.post(
                endpoint,
                json=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                timeout=self.settings.provider_timeout,
                impersonate="chrome",
            )
            if response.status_code >= 400:
                raise RuntimeError(f"AniList HTTP {response.status_code}")
            return response.json()

        return await asyncio.to_thread(_send)

    async def get_schedule(self, days: int = 7, refresh: bool = False) -> dict[str, Any]:
        days = max(1, min(int(days), 14))
        now = self.clock()
        cached = self._cache.get(days)
        if cached and not refresh and now - cached[0] < self.settings.schedule_ttl:
            result = dict(cached[1])
            result["cached"] = True
            return result

        error = ""
        items: list[dict[str, Any]] = []
        source = "anilist"
        try:
            payload = {
                "query": ANILIST_QUERY,
                "variables": {"from": int(now), "to": int(now + days * 86400)},
            }
            data = await self._post(ANILIST_URL, payload)
            schedules = ((data or {}).get("data") or {}).get("Page", {}).get("airingSchedules") or []
            for entry in schedules:
                media = entry.get("media") or {}
                titles = media.get("title") or {}
                items.append(
                    {
                        "title": titles.get("english") or titles.get("romaji") or titles.get("native") or "Unknown",
                        "episode": entry.get("episode"),
                        "airing_at": datetime.fromtimestamp(int(entry.get("airingAt") or 0), tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                        "poster": ((media.get("coverImage") or {}).get("large")),
                        "url": media.get("siteUrl"),
                        "source": "anilist",
                    }
                )
        except Exception as exc:
            error = f"AniList schedule failed: {type(exc).__name__}: {str(exc)[:160]}"
            source = "fallback"

        if not items and source == "fallback":
            items = await self._fallback_items()

        days_map: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            day = str(item.get("airing_at") or "")[:10] or datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
            days_map.setdefault(day, []).append(item)
        day_list = [{"date": day, "items": sorted(entries, key=lambda e: e.get("airing_at") or "")} for day, entries in sorted(days_map.items())]

        result = {
            "source": source,
            "days": day_list,
            "total": len(items),
            "error": error or None,
            "cached": False,
            "generated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        if not error:
            self._cache[days] = (now, dict(result))
        return result

    async def _fallback_items(self) -> list[dict[str, Any]]:
        """Fallback: latest items from production providers, placed on today's date."""
        if not self.providers:
            return []
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        items: list[dict[str, Any]] = []

        async def _latest(name: str, provider: Any) -> list[dict[str, Any]]:
            try:
                rows = await asyncio.wait_for(provider.latest(limit=12), timeout=self.settings.provider_timeout)
            except Exception:
                return []
            out = []
            for row in rows or []:
                out.append(
                    {
                        "title": row.get("title"),
                        "episode": None,
                        "airing_at": now_iso,
                        "poster": row.get("poster"),
                        "url": row.get("url"),
                        "source": name,
                    }
                )
            return out

        results = await asyncio.gather(*(_latest(name, provider) for name, provider in self.providers.items()))
        for group in results:
            items.extend(group)
        return items[:30]
