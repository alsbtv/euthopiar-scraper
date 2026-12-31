"""Obscura headless-browser service.

Wraps the `obscura` CLI + its MCP server so /browser/execute can drive a
shared browser session with a 30s per-call timeout and a 5-minute idle kill.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import shutil
import time
import urllib.request
from pathlib import Path
from typing import Any


class BrowserService:
    def __init__(self, settings: Any):
        self.settings = settings
        bin_path = getattr(settings, "obscura_bin", None)
        self.bin = bin_path or shutil.which("obscura") or "obscura"
        self.port = int(getattr(settings, "obscura_mcp_port", 3099) or 3099)
        self._proc: asyncio.subprocess.Process | None = None
        self._token: str | None = None
        self._last_used: float = 0.0
        self._lock = asyncio.Lock()

    def available(self) -> bool:
        return bool(shutil.which(self.bin) or Path(self.bin).exists())

    async def _run(self, cmd: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            await proc.wait()
            raise TimeoutError("obscura command timed out")
        return proc.returncode or 0, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")

    async def _ensure_mcp(self) -> None:
        async with self._lock:
            if self._proc is not None and self._proc.returncode is None:
                self._last_used = time.time()
                return
            if not self.available():
                raise RuntimeError("obscura binary not found")
            self._token = secrets.token_hex(32)
            env = dict(os.environ)
            env["OBSCURA_MCP_TOKEN"] = self._token
            self._proc = await asyncio.create_subprocess_exec(
                self.bin, "mcp", "--http", "--host", "127.0.0.1", "--port", str(self.port),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=env,
            )
            await asyncio.sleep(2.0)
            self._last_used = time.time()

    def _post_sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp",
            data=data,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self._token}"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())

    async def _mcp_call(self, tool: str, arguments: dict[str, Any]) -> Any:
        await self._ensure_mcp()
        self._last_used = time.time()
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        resp = await asyncio.to_thread(self._post_sync, payload)
        if "error" in resp:
            raise RuntimeError(str(resp["error"].get("message") or resp["error"]))
        result = resp.get("result") or {}
        content = result.get("content") or []
        # flatten text
        texts = [c.get("text", "") for c in content if c.get("type") == "text"]
        images = [c for c in content if c.get("type") == "image"]
        if images:
            return {"image": images[0]}
        return "\n".join(t for t in texts if t).strip()

    async def _fetch(self, args: dict[str, Any]) -> dict[str, Any]:
        url = str(args.get("url") or "").strip()
        if not url:
            raise ValueError("url required")
        fmt = str(args.get("format") or "markdown").lower()
        if fmt not in ("markdown", "text", "html"):
            fmt = "markdown"
        dump = fmt
        # title via eval
        title = ""
        try:
            rc, title_out, _ = await self._run([self.bin, "fetch", url, "--eval", "document.title", "--quiet"], 30.0)
            if rc == 0:
                title = title_out.strip()
        except Exception:
            pass
        rc, content, err = await self._run([self.bin, "fetch", url, "--dump", dump, "--quiet"], 30.0)
        if rc != 0:
            raise RuntimeError(err.strip() or "fetch failed")
        return {"url": url, "title": title, "format": fmt, "content": content}

    async def _close(self) -> dict[str, Any]:
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
            self._token = None
        return {"closed": True}

    async def execute(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        tool = str(payload.get("tool") or "").strip()
        args = payload.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        try:
            if not self.available():
                return False, "obscura binary not found"
            if tool == "obscura_fetch":
                return True, await self._fetch(args)
            if tool == "obscura_navigate":
                url = str(args.get("url") or "").strip()
                if not url:
                    return False, "url required"
                msg = await self._mcp_call("browser_navigate", {"url": url, "waitUntil": args.get("waitUntil", "load")})
                return True, {"url": url, "message": msg}
            if tool == "obscura_snapshot":
                text = await self._mcp_call("browser_snapshot", {})
                return True, {"text": text}
            if tool == "obscura_click":
                mc: dict[str, Any] = {}
                if args.get("ref"):
                    mc["ref"] = args["ref"]
                if args.get("selector"):
                    mc["selector"] = args["selector"]
                msg = await self._mcp_call("browser_click", mc)
                return True, {"message": msg}
            if tool in ("obscura_fill", "obscura_type"):
                mc = {}
                if args.get("ref"):
                    mc["ref"] = args["ref"]
                if args.get("selector"):
                    mc["selector"] = args["selector"]
                if tool == "obscura_fill":
                    mc["value"] = str(args.get("value") or "")
                else:
                    mc["text"] = str(args.get("value") or args.get("text") or "")
                tname = "browser_fill" if tool == "obscura_fill" else "browser_type"
                msg = await self._mcp_call(tname, mc)
                return True, {"message": msg}
            if tool == "obscura_evaluate":
                script = str(args.get("script") or args.get("expression") or "")
                if not script:
                    return False, "script required"
                res = await self._mcp_call("browser_evaluate", {"expression": script, "timeoutMs": args.get("timeoutMs", 5000)})
                return True, {"result": res}
            if tool == "obscura_screenshot":
                width = args.get("width")
                height = args.get("height")
                mc = {}
                if width:
                    mc["width"] = width
                if height:
                    mc["height"] = height
                img = await self._mcp_call("browser_screenshot", mc)
                if isinstance(img, dict) and img.get("image"):
                    b64 = img["image"].get("data", "")
                    if len(b64) > 2 * 1024 * 1024:
                        return False, "screenshot exceeds 2MB"
                    return True, {"mime": img["image"].get("mimeType", "image/png"), "data": b64}
                return True, {"result": img}
            if tool == "obscura_extract":
                url = args.get("url")
                if url:
                    await self._mcp_call("browser_navigate", {"url": url, "waitUntil": "load"})
                pattern = args.get("pattern")
                js = """(function(){
                    const html = document.documentElement.outerHTML || '';
                    const pick = (re) => [...new Set((html.match(re) || []))];
                    const links = Array.from(document.querySelectorAll('a')).map(a=>a.href).filter(Boolean);
                    const videos = Array.from(document.querySelectorAll('video,source')).map(s=>s.src||s.getAttribute('src')).filter(Boolean);
                    return {
                      title: document.title,
                      url: location.href,
                      links: links,
                      videos: videos,
                      m3u8: pick(/https?:\\/\\/[^\\s"'<>]+\\.m3u8[^\\s"'<>]*/g),
                      mp4: pick(/https?:\\/\\/[^\\s"'<>]+\\.mp4[^\\s"'<>]*/g),
                      subtitles: pick(/https?:\\/\\/[^\\s"'<>]+\\.(vtt|srt|ass)[^\\s"'<>]*/g)
                    };
                })()"""
                raw = await self._mcp_call("browser_evaluate", {"expression": js, "timeoutMs": 10000})
                # raw is text; try parse JSON
                data = None
                if isinstance(raw, (dict, list)):
                    data = raw
                elif isinstance(raw, str):
                    try:
                        data = json.loads(raw)
                    except Exception:
                        import re as _re
                        m = _re.search(r"\{.*\}", raw, _re.S)
                        if m:
                            try:
                                data = json.loads(m.group(0))
                            except Exception:
                                data = None
                if data is None:
                    data = {"raw": raw}
                if isinstance(data, dict) and pattern:
                    try:
                        import re
                        rx = re.compile(pattern)
                        for key in ("links", "videos", "m3u8", "mp4", "subtitles"):
                            if key in data and isinstance(data[key], list):
                                data[key] = [x for x in data[key] if rx.search(str(x))]
                    except Exception:
                        pass
                return True, data if data is not None else {"raw": raw}
            if tool == "obscura_close":
                return True, await self._close()
            return False, f"unknown tool: {tool}"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:200]}"