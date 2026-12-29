"""DeepSeek web chat client using an account session token (userToken).

This is the "no API key" path: the server talks to chat.deepseek.com the same
way the website does, with the user's session token. Each completion needs a
proof-of-work answer (DeepSeekHashV1), solved with DeepSeek's own WASM solver.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any

BASE = "https://chat.deepseek.com"
COMPLETION_PATH = "/api/v0/chat/completion"
WASM_PATH = Path(__file__).with_name("deepseek_pow.wasm")
DEFAULT_MODEL_TYPE = "default"

# Solved challenges are cheap to reuse and valid for ~5 minutes.
_pow_cache: dict[str, Any] = {}
_engine_cache: dict[str, Any] = {}


class DeepSeekWebError(RuntimeError):
    pass


def _headers(token: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    h = {
        "accept": "*/*",
        "content-type": "application/json",
        "authorization": f"Bearer {token}",
        "x-client-platform": "web",
        "x-client-version": "1.0.0-always",
        "x-app-version": "20241129.1",
        "x-client-locale": "ar",
        "x-client-timezone-offset": "14400",
        "origin": BASE,
        "referer": f"{BASE}/",
    }
    if extra:
        h.update(extra)
    return h


def _solve_pow(challenge: dict[str, Any]) -> int:
    """Solve DeepSeekHashV1 with the site's WASM module (wasmtime)."""
    import wasmtime

    key = str(challenge.get("challenge") or "")
    cached = _pow_cache.get(key)
    if cached and cached.get("expire_at", 0) > time.time():
        return int(cached["answer"])

    if "module" not in _engine_cache:
        engine = wasmtime.Engine()
        module = wasmtime.Module(engine, WASM_PATH.read_bytes())
        store = wasmtime.Store(engine)
        linker = wasmtime.Linker(engine)
        linker.define_wasi()
        instance = linker.instantiate(store, module)
        exports = instance.exports(store)
        _engine_cache.update(
            engine=engine,
            store=store,
            memory=exports["memory"],
            solve=exports["wasm_solve"],
            stack=exports["__wbindgen_add_to_stack_pointer"],
            alloc=exports["__wbindgen_export_0"],
        )
    cache = _engine_cache
    store = cache["store"]
    memory = cache["memory"]
    solve_fn = cache["solve"]
    stack_fn = cache["stack"]
    alloc_fn = cache["alloc"]

    prefix = f"{challenge['salt']}_{challenge['expire_at']}_"

    def write_str(s: str) -> tuple[int, int]:
        data = s.encode("utf-8")
        ptr = alloc_fn(store, len(data), 1)
        view = memory.data_ptr(store)
        for i, byte in enumerate(data):
            view[ptr + i] = byte
        return ptr, len(data)

    sp = stack_fn(store, -16)
    try:
        c_ptr, c_len = write_str(key)
        p_ptr, p_len = write_str(prefix)
        solve_fn(store, sp, c_ptr, c_len, p_ptr, p_len, float(challenge.get("difficulty") or 144000))
        view = memory.data_ptr(store)
        status = int.from_bytes(bytes(view[sp : sp + 4]), "little", signed=True)
        if status == 0:
            raise DeepSeekWebError("pow: no solution found")
        raw = bytes(view[sp + 8 : sp + 16])
        value = int.from_bytes(raw, "little")  # placeholder, replaced below
        import struct

        value = int(struct.unpack("<d", raw)[0])
    finally:
        stack_fn(store, 16)
    _pow_cache[key] = {"answer": value, "expire_at": float(challenge.get("expire_at") or 0) / 1000.0 - 5}
    return value


def _pow_header(challenge: dict[str, Any]) -> str:
    answer = _solve_pow(challenge)
    payload = {
        "algorithm": challenge.get("algorithm", "DeepSeekHashV1"),
        "challenge": challenge["challenge"],
        "salt": challenge["salt"],
        "answer": answer,
        "signature": challenge["signature"],
        "target_path": challenge.get("target_path", COMPLETION_PATH),
    }
    return base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()


def _post_json(url: str, token: str, body: dict[str, Any], extra_headers: dict[str, str] | None = None, timeout: float = 20.0) -> dict[str, Any]:
    from curl_cffi import requests

    response = requests.post(url, headers=_headers(token, extra_headers), json=body, impersonate="chrome", timeout=timeout)
    if response.status_code >= 400:
        raise DeepSeekWebError(f"HTTP {response.status_code}: {response.text[:160]}")
    try:
        return response.json()
    except ValueError as exc:
        raise DeepSeekWebError(f"invalid JSON: {response.text[:160]}") from exc


def _create_session(token: str) -> str:
    payload = _post_json(f"{BASE}/api/v0/chat_session/create", token, {})
    try:
        session_id = payload["data"]["biz_data"]["chat_session"]["id"]
    except (KeyError, TypeError) as exc:
        raise DeepSeekWebError(f"chat_session/create failed: {str(payload)[:160]}") from exc
    if not session_id:
        raise DeepSeekWebError("chat_session/create returned no id")
    return str(session_id)


def _challenge(token: str) -> dict[str, Any]:
    payload = _post_json(f"{BASE}/api/v0/chat/create_pow_challenge", token, {"target_path": COMPLETION_PATH})
    try:
        challenge = payload["data"]["biz_data"]["challenge"]
    except (KeyError, TypeError) as exc:
        raise DeepSeekWebError(f"create_pow_challenge failed: {str(payload)[:160]}") from exc
    return challenge


def _complete(token: str, prompt: str, thinking: bool = False, timeout: float = 60.0) -> str:
    """Send one prompt and return the reply text."""
    from curl_cffi import requests

    session_id = _create_session(token)
    challenge = _challenge(token)
    pow_header = _pow_header(challenge)
    body = {
        "chat_session_id": session_id,
        "parent_message_id": None,
        "model_type": DEFAULT_MODEL_TYPE if not thinking else "expert",
        "prompt": prompt,
        "ref_file_ids": [],
        "thinking_enabled": thinking,
        "search_enabled": False,
        "action": None,
        "preempt": False,
    }
    response = requests.post(
        f"{BASE}{COMPLETION_PATH}",
        headers=_headers(token, {"x-ds-pow-response": pow_header, "accept": "text/event-stream"}),
        json=body,
        impersonate="chrome",
        timeout=timeout,
        stream=True,
    )
    if response.status_code >= 400:
        raise DeepSeekWebError(f"completion HTTP {response.status_code}: {response.text[:160]}")

    parts: list[str] = []
    buffer = ""

    def _handle(line: str) -> bool:
        """Parse one SSE line; return True when the stream is finished."""
        line = line.strip()
        if not line.startswith("data:"):
            return False
        data = line[5:].strip()
        if not data or data == "[DONE]":
            return False
        try:
            event = json.loads(data)
        except ValueError:
            return False
        if not isinstance(event, dict):
            return False
        if event.get("type") == "error":
            raise DeepSeekWebError(f"completion error: {str(event.get('content') or event)[:160]}")
        path = str(event.get("p") or "")
        value = event.get("v")
        if isinstance(value, str):
            if not path and set(event) == {"v"}:
                parts.append(value)
            elif path.endswith("/content") or path.endswith("fragments/-1/content"):
                parts.append(value)
            elif path == "response/status" and value == "FINISHED":
                return True
        return False

    for chunk in response.iter_content():
        text = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else str(chunk)
        buffer += text
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            if _handle(line):
                buffer = ""
                break
    if buffer.strip():
        _handle(buffer)
    reply = "".join(parts).strip()
    if not reply:
        raise DeepSeekWebError("completion returned no text")
    return reply


def chat_with_token(token: str, messages: list[dict[str, str]], timeout: float = 60.0) -> dict[str, Any]:
    """OpenAI-style message list -> reply dict with text/model/provider."""
    system_prompt = "\n\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system").strip()
    turns = [m for m in messages if m.get("role") != "system"]
    prompt = ""
    if system_prompt:
        prompt += system_prompt + "\n\n"
    if len(turns) == 1:
        prompt += str(turns[-1].get("content") or "")
    else:
        lines = []
        for m in turns:
            role = "المستخدم" if m.get("role") == "user" else "المساعد"
            lines.append(f"{role}: {m.get('content')}")
        prompt += "\n".join(lines)
        lines.append("المساعد:")
        prompt += "\n" + "المساعد:"
    text = _complete(token, prompt.strip(), timeout=timeout)
    return {"reply": text, "model": "deepseek-chat-web", "provider": "deepseek", "usage": {}}


async def chat_async(token: str, messages: list[dict[str, str]], timeout: float = 60.0) -> dict[str, Any]:
    return await asyncio.to_thread(chat_with_token, token, messages, timeout)
