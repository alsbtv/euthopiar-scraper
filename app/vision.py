"""Image search: recognise an anime frame from a picture.

Uses the keyless trace.moe API (GET with an image URL or POST with the raw
image bytes) and returns candidate titles with their similarity.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from typing import Any
from urllib.parse import quote

TRACE_MOE = "https://api.trace.moe/search?anilistInfo&cutBorders"


def _decode_data_url(raw: str) -> bytes | None:
    if not raw.startswith("data:"):
        return None
    head, _, body = raw.partition(",")
    if ";base64" not in head or not body:
        return None
    try:
        return base64.b64decode(body, validate=False)
    except (binascii.Error, ValueError):
        return None


def _parse(payload: dict[str, Any]) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for item in payload.get("result") or []:
        anilist = item.get("anilist") or {}
        titles = anilist.get("title") or {}
        english = str(titles.get("english") or "").strip()
        romaji = str(titles.get("romaji") or "").strip()
        native = str(titles.get("native") or "").strip()
        syn = [str(x.get("title") or "").strip() for x in (item.get("synonyms") or []) if isinstance(x, dict)]
        primary = english or romaji or native or str(item.get("title") or "").strip()
        if not primary:
            continue
        names: list[str] = []
        for value in [primary, english, romaji, native, *syn]:
            if value and value not in names:
                names.append(value)
        matches.append(
            {
                "title": primary,
                "titles": names,
                "similarity": round(float(item.get("similarity") or 0), 3),
                "anilist_id": anilist.get("id"),
                "is_anime": True,
                "episode": item.get("episode"),
                "from": item.get("from"),
                "to": item.get("to"),
            }
        )
    matches.sort(key=lambda m: m["similarity"], reverse=True)
    return matches


class ImageSearch:
    async def recognize(self, raw: str) -> dict[str, Any]:
        value = (raw or "").strip()
        if not value:
            return {"ok": False, "provider": "trace.moe", "matches": [], "error": "image is empty"}
        binary = _decode_data_url(value)
        base64_only = ""
        if binary is None and not value.startswith(("http://", "https://")):
            # Allow a bare base64 blob as well.
            try:
                binary = base64.b64decode(value, validate=False)
                base64_only = value
            except (binascii.Error, ValueError):
                binary = None
                base64_only = ""
        use_url = value.startswith(("http://", "https://"))

        def _send() -> dict[str, Any]:
            from curl_cffi import requests

            timeout = 45
            if use_url:
                response = requests.get(
                    TRACE_MOE + "&url=" + quote(value, safe=""),
                    impersonate="chrome",
                    timeout=timeout,
                )
            elif binary:
                response = requests.post(
                    TRACE_MOE,
                    data=binary,
                    headers={"Content-Type": "image/jpeg"},
                    impersonate="chrome",
                    timeout=timeout,
                )
            else:
                raise ValueError("image must be an http(s) URL, a data URL or base64")
            if response.status_code == 402:
                raise RuntimeError("quota finished")
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}")
            return response.json()

        try:
            payload = await asyncio.wait_for(asyncio.to_thread(_send), timeout=50)
        except Exception as exc:
            return {"ok": False, "provider": "trace.moe", "matches": [], "error": str(exc)[:200]}
        if payload.get("error"):
            return {"ok": False, "provider": "trace.moe", "matches": [], "error": str(payload["error"])[:200]}
        matches = _parse(payload)
        if not matches:
            return {"ok": False, "provider": "trace.moe", "matches": [], "error": "no match found"}
        return {"ok": True, "provider": "trace.moe", "matches": matches[:5]}
