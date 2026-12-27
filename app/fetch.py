"""HTTP fetching with curl_cffi (Chrome fingerprint), retries, cache and an optional browser fallback."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from .config import Settings
from .db import Database
from .models import FetchResult

RequestFn = Callable[[str, dict[str, str]], Awaitable[tuple[int, str, dict[str, str]]]]

CHALLENGE_MARKERS = (
    "just a moment",
    "cf-chl",
    "challenge-platform",
    "attention required",
    "verify you are human",
    "enable javascript and cookies to continue",
    "captcha",
    "checking your browser",
)
BLOCK_STATUSES = {403, 429, 503, 520, 521, 522, 524}
RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


def _age_seconds(iso_ts: str) -> float:
    try:
        ts = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - ts).total_seconds()
    except (ValueError, TypeError):
        return float("inf")


def is_challenge_response(status_code: int, text: str) -> bool:
    """Detect Cloudflare / anti-bot challenge pages. Uses selectolax for HTML."""
    if status_code not in BLOCK_STATUSES and status_code != 200:
        return False
    sample = text[:20000] if text else ""
    lower = sample.lower()
    if any(marker in lower for marker in CHALLENGE_MARKERS):
        return True
    if "<html" in lower:
        try:
            tree = HTMLParser(sample)
            title = ""
            if tree.head and tree.head.css_first("title"):
                title = tree.head.css_first("title").text(strip=True) or ""
            if any(m in title.lower() for m in ("just a moment", "attention required", "access denied")):
                return True
        except Exception:  # pragma: no cover - defensive, parser is lenient
            pass
    return False


def _content_type(headers: dict[str, str]) -> str:
    for key, value in headers.items():
        if key.lower() == "content-type":
            return str(value)
    return ""


class Fetcher:
    """Async fetcher:

    1. Fresh cache -> returned directly (strong caching).
    2. curl_cffi with Chrome impersonation -> retries with exponential backoff + jitter.
    3. Challenge / blocked detection -> marks ``needs_proxy``.
    4. Optional headless browser fallback only when enabled and installed.
    """

    def __init__(
        self,
        db: Database,
        settings: Settings,
        request_fn: RequestFn | None = None,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ):
        self.db = db
        self.settings = settings
        self._request_fn = request_fn
        self._sleep = sleep_fn
        self._session: Any = None
        self._session_lock = asyncio.Lock()

    async def _default_request(self, url: str, headers: dict[str, str]) -> tuple[int, str, dict[str, str]]:
        from curl_cffi.requests import AsyncSession  # imported lazily

        async with self._session_lock:
            if self._session is None:
                self._session = AsyncSession(
                    impersonate=self.settings.impersonate,
                    timeout=self.settings.timeout,
                )
        proxies = None
        if self.settings.proxy:
            proxies = {"http": self.settings.proxy, "https": self.settings.proxy}
        response = await self._session.request(
            "GET",
            url,
            headers=headers,
            timeout=self.settings.timeout,
            allow_redirects=True,
            proxies=proxies,
        )
        text = response.text
        if not text:
            try:
                text = response.content.decode("utf-8", errors="replace")
            except Exception:
                text = ""
        return int(response.status_code), text, {str(k): str(v) for k, v in dict(response.headers).items()}

    async def _browser_fetch(self, url: str) -> tuple[int, str, dict[str, str]] | None:
        """Optional stealth browser fallback. Skipped when playwright is not installed."""
        if not self.settings.enable_browser_fallback:
            return None
        try:
            from playwright.async_api import async_playwright
        except Exception:
            return None
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(user_agent=self.settings.user_agent, locale="en-US")
                page = await context.new_page()
                response = await page.goto(url, timeout=int(self.settings.timeout * 1000), wait_until="domcontentloaded")
                await page.wait_for_timeout(1500)
                text = await page.content()
                status = response.status if response else 0
                headers = dict(response.headers) if response else {}
                await browser.close()
                return status, text, headers
        except Exception:
            return None

    async def fetch(self, url: str, force: bool = False) -> FetchResult:
        cached = self.db.get_cache(url)
        if cached and not force:
            if cached["status_code"] == 200 and _age_seconds(cached["fetched_at"]) < self.settings.cache_ttl:
                headers = _parse_headers(cached.get("headers"))
                return FetchResult(
                    url=url,
                    ok=True,
                    status_code=cached["status_code"],
                    text=cached["body"],
                    headers=headers,
                    content_type=_content_type(headers),
                    from_cache=True,
                )

        headers = {
            "User-Agent": self.settings.user_agent,
            "Accept": "application/json,text/html,text/plain,application/xml,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        }
        stale_ok = bool(cached and cached["status_code"] == 200)
        if stale_ok and not force:
            if cached.get("etag"):
                headers["If-None-Match"] = cached["etag"]
            if cached.get("last_modified"):
                headers["If-Modified-Since"] = cached["last_modified"]

        request = self._request_fn or self._default_request
        attempts = 0
        last_error = ""
        needs_proxy = False
        last_status = 0
        max_attempts = max(1, self.settings.max_retries + 1)

        while attempts < max_attempts:
            attempts += 1
            try:
                status, text, resp_headers = await request(url, headers)
            except Exception as exc:  # network error / timeout
                last_error = f"network error: {type(exc).__name__}: {str(exc)[:160]}"
                if attempts < max_attempts:
                    await self._sleep(self._backoff(attempts))
                    continue
                break

            last_status = status
            resp_headers = resp_headers or {}

            if status == 304 and stale_ok:
                self.db.touch_cache(url, 200)
                cached_headers = _parse_headers(cached.get("headers"))
                return FetchResult(
                    url=url,
                    ok=True,
                    status_code=200,
                    text=cached["body"],
                    headers=cached_headers,
                    content_type=_content_type(cached_headers),
                    from_cache=True,
                    attempts=attempts,
                )

            if 200 <= status < 300:
                self.db.put_cache(
                    url,
                    status,
                    text,
                    resp_headers,
                    etag=_header(resp_headers, "etag"),
                    last_modified=_header(resp_headers, "last-modified"),
                )
                return FetchResult(
                    url=url,
                    ok=True,
                    status_code=status,
                    text=text,
                    headers=resp_headers,
                    content_type=_content_type(resp_headers),
                    attempts=attempts,
                )

            if is_challenge_response(status, text):
                needs_proxy = True
                last_error = f"blocked by anti-bot challenge (HTTP {status}); rerun with SCRAPER_PROXY or ENABLE_BROWSER_FALLBACK=1"
                if attempts < max_attempts:
                    await self._sleep(self._backoff(attempts))
                    continue
                break

            if status in RETRYABLE_STATUSES or status >= 500:
                last_error = f"HTTP {status} {_reason(text)}".strip()
                if attempts < max_attempts:
                    await self._sleep(self._backoff(attempts))
                    continue
                break

            # Non-retryable client error (404, 400, 401, ...).
            last_error = f"HTTP {status} error".strip()
            break

        if self.settings.enable_browser_fallback and (needs_proxy or not last_status):
            browser_result = await self._browser_fetch(url)
            if browser_result:
                status, text, resp_headers = browser_result
                if 200 <= status < 300 and not is_challenge_response(status, text):
                    self.db.put_cache(url, status, text, resp_headers or {})
                    return FetchResult(
                        url=url,
                        ok=True,
                        status_code=status,
                        text=text,
                        headers=resp_headers or {},
                        content_type=_content_type(resp_headers or {}),
                        attempts=attempts,
                    )
                needs_proxy = is_challenge_response(status, text) or needs_proxy
                last_error = f"browser fallback failed (HTTP {status})"

        return FetchResult(
            url=url,
            ok=False,
            status_code=last_status,
            needs_proxy=needs_proxy,
            error=last_error or "request failed",
            attempts=attempts,
        )

    def _backoff(self, attempt: int) -> float:
        base = self.settings.backoff_base * (2 ** (attempt - 1))
        jitter = random.uniform(0.5, 1.0)
        return min(base * jitter, 30.0)

    async def close(self) -> None:
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                pass
            self._session = None


def _parse_headers(raw: Any) -> dict[str, str]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        import json

        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def _header(headers: dict[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return str(value)
    return None


def _reason(text: str) -> str:
    if not text:
        return ""
    try:
        tree = HTMLParser(text[:5000])
        if tree.body:
            snippet = " ".join(tree.body.text(separator=" ").split())
            return snippet[:120]
    except Exception:
        pass
    return " ".join(text.split())[:120]
