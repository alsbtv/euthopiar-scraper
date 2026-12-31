"""Keyless text translation to Arabic with memory + SQLite cache.

Provider order:
1. MyMemory free API (fast, keyless).
2. The free AI provider chain (``app.freeai``) as fallback.

Results are cached in memory and in the ``app_meta`` table under ``tr:v1:``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any
from urllib.parse import quote

from .config import Settings
from .freeai import free_chat
from .localize import has_arabic

MYMEMORY_URL = "https://api.mymemory.translated.net/get"
TRANSLATE_SYSTEM = (
    "أنت مترجم عربي. أعد الترجمة العربية فقط دون أي شرح أو إضافات، واكتب كل الكلمات بحروف عربية فقط."
)


def _cache_key(text: str, target: str) -> str:
    raw = f"{target}:{text.strip()}"
    return "tr:v1:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _chunks(text: str, limit: int = 450) -> list[str]:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return [text] if text else []
    parts: list[str] = []
    current = ""
    for sentence in text.replace("\n", " ").split(". "):
        sentence = sentence.strip()
        if not sentence:
            continue
        piece = sentence if sentence.endswith(".") else sentence + "."
        if len(current) + len(piece) + 1 <= limit:
            current = (current + " " + piece).strip()
        else:
            if current:
                parts.append(current)
            current = piece[:limit]
    if current:
        parts.append(current)
    return parts


def _detect_source(text: str) -> str:
    if has_arabic(text):
        return "ar"
    # Cyrillic text -> Russian; anything else -> English.
    import re

    if re.search(r"[\u0400-\u04FF]", text):
        return "ru"
    return "en"


class TranslateService:
    """Translate text to Arabic using free keyless providers with caching."""

    def __init__(
        self,
        settings: Settings,
        db: Any | None = None,
        transport: Any | None = None,
        ttl: int = 30 * 24 * 3600,
    ):
        self.settings = settings
        self.db = db
        self._transport = transport
        self.ttl = ttl
        self._memory: dict[str, tuple[float, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ----------------------------------------------------------------- cache

    def _cache_get(self, key: str) -> dict[str, Any] | None:
        now = time.time()
        entry = self._memory.get(key)
        if entry and entry[0] > now:
            return entry[1]
        if self.db is not None:
            raw = self.db.get_meta(key)
            if raw:
                try:
                    stored = json.loads(raw)
                except ValueError:
                    stored = None
                if isinstance(stored, dict) and stored.get("expires_at", 0) > now:
                    payload = {k: v for k, v in stored.items() if k != "expires_at"}
                    self._memory[key] = (stored["expires_at"], payload)
                    return payload
        return None

    def _cache_put(self, key: str, payload: dict[str, Any]) -> None:
        expires = time.time() + self.ttl
        self._memory[key] = (expires, payload)
        if self.db is not None:
            stored = dict(payload)
            stored["expires_at"] = expires
            self.db.set_meta(key, json.dumps(stored, ensure_ascii=False))

    # ------------------------------------------------------------- providers

    async def _mymemory(self, text: str, source: str) -> str:
        url = f"{MYMEMORY_URL}?q={quote(text, safe='')}&langpair={source}|ar"

        def _send() -> str:
            from curl_cffi import requests

            response = requests.get(url, timeout=8, impersonate="chrome")
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}")
            payload = response.json()
            if payload.get("quotaFinished"):
                raise RuntimeError("quota finished")
            status = payload.get("responseStatus")
            if status not in (200, "200", None):
                raise RuntimeError(f"status {status}")
            value = str(((payload.get("responseData") or {}).get("translatedText")) or "").strip()
            if not value or not has_arabic(value):
                raise RuntimeError("not Arabic")
            return value

        if self._transport is not None:
            # Tests can inject a transport: (method, url, payload, timeout) -> (status, text)
            status, body = await self._transport("GET", url, None, 8.0)
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")
            payload = json.loads(body)
            value = str(((payload.get("responseData") or {}).get("translatedText")) or "").strip()
            if not value or not has_arabic(value):
                raise RuntimeError("not Arabic")
            return value
        return await asyncio.wait_for(asyncio.to_thread(_send), timeout=9)

    async def _freeai(self, text: str) -> str:
        if self._transport is not None:
            raise RuntimeError("skipped")
        result = await free_chat(
            [
                {"role": "system", "content": TRANSLATE_SYSTEM},
                {"role": "user", "content": f"ترجم إلى العربية: {text}"},
            ],
            proxy=self.settings.proxy,
            timeout=9.0,
            require_arabic=True,
        )
        reply = str(result.get("reply") or "").strip()
        if not reply or not has_arabic(reply):
            raise RuntimeError("not Arabic")
        return reply

    async def to_english(self, text: str) -> str:
        """Translate an Arabic search query into English for the catalog index."""
        original = (text or "").strip()
        if not original or not has_arabic(original):
            return original
        url = f"{MYMEMORY_URL}?q={quote(original, safe='')}&langpair=ar|en"

        def _send() -> str:
            from curl_cffi import requests

            response = requests.get(url, timeout=8, impersonate="chrome")
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}")
            payload = response.json()
            value = str(((payload.get("responseData") or {}).get("translatedText")) or "").strip()
            if not value or has_arabic(value):
                raise RuntimeError("not English")
            return value

        try:
            return await asyncio.wait_for(asyncio.to_thread(_send), timeout=9)
        except Exception:
            return ""

    async def translate_batch(
        self,
        lines: list[str],
        target: str = "ar",
        concurrency: int = 6,
    ) -> list[dict[str, Any]]:
        """Translate many short lines (subtitle cues) at once, keeping order."""
        target = (target or "ar").lower()[:8]
        results: list[dict[str, Any]] = [
            {
                "index": i,
                "original": (line or ""),
                "translation": (line or ""),
                "ok": True,
                "cached": False,
                "provider": "pending",
            }
            for i, line in enumerate(lines)
        ]
        semaphore = asyncio.Semaphore(max(1, int(concurrency)))

        async def run(i: int, line: str) -> None:
            text = (line or "").strip()
            if not text:
                results[i].update({"translation": "", "provider": "empty"})
                return
            async with semaphore:
                out = await self.translate(text, target=target)
            results[i].update(
                {
                    "translation": out.get("translation") or text,
                    "ok": bool(out.get("ok")),
                    "cached": bool(out.get("cached")),
                    "provider": out.get("provider") or "",
                }
            )

        await asyncio.gather(*(run(i, line) for i, line in enumerate(lines)))
        return results

    async def translate(self, text: str, target: str = "ar") -> dict[str, Any]:
        original = (text or "").strip()
        target = (target or "ar").lower()[:8]
        if not original:
            return {
                "text": "",
                "translation": "",
                "translated_text": "",
                "translated": "",
                "original": "",
                "to": target,
                "provider": "",
                "cached": False,
                "ok": True,
                "status": "empty",
            }
        if target == "ar" and has_arabic(original):
            return {
                "text": original,
                "translation": original,
                "translated_text": original,
                "translated": original,
                "original": original,
                "to": target,
                "provider": "same-language",
                "cached": False,
                "ok": True,
                "status": "same-language",
            }
        key = _cache_key(original, target)
        cached = self._cache_get(key)
        if cached is not None:
            out = dict(cached)
            out["cached"] = True
            return out
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache_get(key)
            if cached is not None:
                out = dict(cached)
                out["cached"] = True
                return out
            source = _detect_source(original)
            chunks = _chunks(original)
            translated_parts: list[str] = []
            provider = ""
            errors: list[str] = []
            for chunk in chunks:
                value = ""
                try:
                    value = await self._mymemory(chunk, source)
                    provider = "mymemory"
                except Exception as exc:
                    errors.append(f"mymemory: {type(exc).__name__}: {str(exc)[:80]}")
                if not value:
                    try:
                        value = await self._freeai(chunk)
                        provider = "freeai"
                    except Exception as exc:
                        errors.append(f"freeai: {type(exc).__name__}: {str(exc)[:80]}")
                if not value:
                    break
                translated_parts.append(value)
            translated = " ".join(translated_parts).strip()
            if not translated:
                return {
                    "text": original,
                    "translation": "",
                    "translated_text": "",
                    "translated": "",
                    "original": original,
                    "to": target,
                    "provider": "",
                    "cached": False,
                    "ok": False,
                    "status": "failed",
                    "error": "translation providers failed; original text returned",
                    "errors": errors,
                }
            payload: dict[str, Any] = {
                "text": translated,
                "translation": translated,
                "translated_text": translated,
                "translated": translated,
                "original": original,
                "to": target,
                "provider": provider,
                "ok": True,
                "status": "translated",
            }
            self._cache_put(key, payload)
            out = dict(payload)
            out["cached"] = False
            return out
