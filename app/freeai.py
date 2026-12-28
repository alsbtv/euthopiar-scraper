"""Free, keyless AI providers (no API key) with automatic fallback.

Every provider gets a short timeout (10s by default). A provider is skipped if
it fails, returns an empty reply, or (when required) does not answer in Arabic.
A configured proxy is used only when the direct request is blocked or rate
limited.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Awaitable, Callable
from urllib.parse import quote

FreeTransport = Callable[[str, dict[str, str], dict[str, Any] | None, float], Awaitable[tuple[int, str]]]

POLLINATIONS_GET_URL = "https://text.pollinations.ai"
BLOCK_STATUSES = (402, 403, 429, 503, 520, 521, 522, 524)

# OpenAI-compatible keyless endpoints. Order matters: fastest/most reliable first.
OPENAI_PROVIDERS: list[dict[str, str]] = [
    {
        "name": "pollinations",
        "url": "https://text.pollinations.ai/openai",
        "model": "openai",
        "kind": "pollinations",
    },
    {
        "name": "kilo",
        "url": "https://ai-gateway.kilo.ai/api/v1/chat/completions",
        "model": "kilo-auto/free",
        "kind": "openai",
    },
    {
        "name": "apisfreellm",
        "url": "https://api.apisfreellm.com/v1/chat/completions",
        "model": "free-ai",
        "kind": "openai",
    },
    {
        "name": "flm",
        "url": "https://flm.stonech.at/v1/chat/completions",
        "model": "auto",
        "kind": "openai",
    },
    {
        "name": "apiaifree",
        "url": "https://api.apiaifree.com/v1/chat/completions",
        "model": "free-ai",
        "kind": "openai",
    },
]

_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")


class FreeProvidersFailed(RuntimeError):
    def __init__(self, errors: list[str]):
        super().__init__("all free AI providers failed")
        self.errors = errors


def has_arabic(text: str | None) -> bool:
    return bool(text and _ARABIC_RE.search(text))


async def _http(
    method: str,
    url: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str],
    timeout: float,
    proxy: str | None,
    transport: FreeTransport | None,
) -> tuple[int, str]:
    """Direct request; retry through the proxy only when blocked / rate limited."""
    if transport is not None:
        return await transport(url, headers, payload, timeout)

    def _send(with_proxy: bool) -> tuple[int, str]:
        from curl_cffi import requests

        proxies = None
        if with_proxy and proxy:
            proxies = {"http": proxy, "https": proxy}
        if method == "POST":
            response = requests.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
                timeout=timeout,
                impersonate="chrome",
                proxies=proxies,
            )
        else:
            response = requests.get(
                url,
                headers={"Accept": "text/plain,application/json", **headers},
                timeout=timeout,
                impersonate="chrome",
                proxies=proxies,
            )
        return int(response.status_code), response.text or ""

    try:
        status, text = await asyncio.wait_for(asyncio.to_thread(_send, False), timeout=timeout)
    except asyncio.TimeoutError:
        raise
    except Exception as exc:
        if not proxy:
            raise
        return await asyncio.wait_for(asyncio.to_thread(_send, True), timeout=timeout)

    blocked = status in BLOCK_STATUSES or "free limit reached" in text.lower()[:600]
    if blocked and proxy:
        try:
            status, text = await asyncio.wait_for(asyncio.to_thread(_send, True), timeout=timeout)
        except Exception:
            pass
    return status, text


def _parse_openai(text: str) -> tuple[str, str]:
    data = json.loads(text)
    model = str(data.get("model") or "")
    choices = data.get("choices") or []
    content = ""
    if choices:
        message = (choices[0] or {}).get("message") or {}
        content = str(message.get("content") or "").strip()
        if not content:
            content = str((choices[0] or {}).get("text") or "").strip()
    return content, model


async def _call_provider(
    provider: dict[str, str],
    messages: list[dict[str, str]],
    timeout: float,
    proxy: str | None,
    transport: FreeTransport | None,
) -> tuple[str, str]:
    """Return (reply, model) from one provider."""
    if provider.get("kind") == "pollinations-get":
        system_text = ""
        user_text = ""
        for item in messages:
            if item.get("role") == "system":
                system_text = str(item.get("content") or "")
            elif item.get("role") == "user":
                user_text = str(item.get("content") or "")
        url = (
            f"{POLLINATIONS_GET_URL}/{quote(user_text or 'مرحبا', safe='')}"
            f"?model=openai&temperature=0.3&private=false"
            f"&system={quote(system_text, safe='')}"
        )
        status, text = await _http("GET", url, None, {}, timeout, proxy, transport)
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")
        reply = (text or "").strip()
        if not reply:
            raise RuntimeError("empty reply")
        return reply, "pollinations-openai"

    payload: dict[str, Any] = {
        "model": provider["model"],
        "messages": messages,
        "temperature": 0.3,
        "stream": False,
    }
    if provider["kind"] == "pollinations":
        payload["private"] = False
    status, text = await _http("POST", provider["url"], payload, {}, timeout, proxy, transport)
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    try:
        content, model = _parse_openai(text)
    except ValueError as exc:
        raise RuntimeError("invalid JSON") from exc
    if not content:
        raise RuntimeError("empty reply")
    return content, model or provider["model"]


async def free_chat(
    messages: list[dict[str, str]],
    proxy: str | None = None,
    timeout: float = 10.0,
    transport: FreeTransport | None = None,
    require_arabic: bool = True,
) -> dict[str, Any]:
    """Try free providers in order. Return reply + provider + model, or raise."""
    errors: list[str] = []
    chain = list(OPENAI_PROVIDERS)
    chain.insert(1, {"name": "pollinations-get", "kind": "pollinations-get"})
    for provider in chain:
        name = provider["name"]
        try:
            reply, model = await asyncio.wait_for(
                _call_provider(provider, messages, timeout, proxy, transport),
                timeout=timeout + 1,
            )
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        if require_arabic and not has_arabic(reply):
            errors.append(f"{name}: reply is not Arabic")
            continue
        return {
            "reply": reply,
            "model": model,
            "provider": name,
            "errors": errors,
        }
    raise FreeProvidersFailed(errors)
