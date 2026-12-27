"""Server-side assistant (DeepSeek). The API key stays on the server; clients never send keys."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from .config import Settings

Transport = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]

SYSTEM_PROMPT = (
    "You are the assistant inside Euthopiar, an Arabic app for discovering and tracking anime, "
    "movies and series. Answer in the user's language (Arabic by default). Be brief and useful. "
    "Help with titles, seasons, episodes, sources and app features. Never claim to have played, "
    "downloaded or stored video. Do not provide or invent stream URLs."
)


class ServiceDisabled(RuntimeError):
    """Raised when an optional service has no configured key."""


class AssistantService:
    def __init__(self, settings: Settings, transport: Transport | None = None):
        self.settings = settings
        self._transport = transport

    @property
    def enabled(self) -> bool:
        return self.settings.assistant_enabled

    async def _post(self, endpoint: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            return await self._transport(endpoint, api_key, payload)

        def _send() -> dict[str, Any]:
            from curl_cffi import requests

            response = requests.post(
                endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                timeout=45,
                impersonate="chrome",
            )
            if response.status_code >= 400:
                raise RuntimeError(f"assistant provider HTTP {response.status_code}: {response.text[:160]}")
            return response.json()

        return await asyncio.to_thread(_send)

    async def chat(self, message: str, history: list[dict[str, str]] | None = None) -> dict[str, Any]:
        if not self.enabled:
            raise ServiceDisabled("assistant disabled: DEEPSEEK_API_KEY is not set")
        messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        for turn in (history or [])[-10:]:
            role = turn.get("role")
            content = str(turn.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content[:4000]})
        messages.append({"role": "user", "content": message})

        payload = {
            "model": self.settings.deepseek_model,
            "messages": messages,
            "temperature": 0.4,
            "stream": False,
        }
        endpoint = f"{self.settings.deepseek_base_url}/chat/completions"
        data = await self._post(endpoint, self.settings.deepseek_api_key or "", payload)
        choices = data.get("choices") or []
        content = ""
        if choices:
            message_obj = choices[0].get("message") or {}
            content = str(message_obj.get("content") or "").strip()
        if not content:
            raise RuntimeError("assistant provider returned an empty reply")
        return {
            "reply": content,
            "model": data.get("model") or self.settings.deepseek_model,
            "usage": data.get("usage") or {},
            "disabled": False,
        }
