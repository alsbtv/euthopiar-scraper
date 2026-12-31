"""Store the catalog snapshot on a GitHub release so Render's ephemeral disk
never loses the built catalog.

The server uploads ``cache_snapshot.json.gz`` after a cache export and downloads
it at startup when the local SQLite cache is empty.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def _request(url: str, token: str, method: str = "GET", data: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "euthopiar-scraper")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=600) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def download_snapshot(url: str, dest: str | Path) -> dict[str, Any]:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "euthopiar-scraper"})
    with urllib.request.urlopen(req, timeout=600) as response, open(tmp, "wb") as handle:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            handle.write(chunk)
    tmp.replace(dest)
    return {"downloaded": True, "bytes": dest.stat().st_size, "path": str(dest)}


def upload_snapshot(path: str | Path, token: str | None = None, repo: str | None = None, tag: str | None = None, name: str | None = None) -> dict[str, Any]:
    token = (token or os.getenv("GITHUB_TOKEN") or "").strip()
    repo = repo or os.getenv("GITHUB_SNAPSHOT_REPO") or "alsbtv/anima-builds"
    tag = tag or os.getenv("GITHUB_SNAPSHOT_TAG") or "cache-snapshot"
    if not token:
        return {"uploaded": False, "error": "GITHUB_TOKEN is not set"}
    path = Path(path)
    name = name or path.name
    api = f"https://api.github.com/repos/{repo}"
    status, body = _request(f"{api}/releases/tags/{tag}", token)
    release: dict[str, Any] | None = None
    if status == 200:
        release = json.loads(body)
    else:
        payload = json.dumps({"tag_name": tag, "name": "Catalog snapshot", "body": "Automatic catalog snapshot from euthopiar-scraper"}).encode()
        status, body = _request(f"{api}/releases", token, method="POST", data=payload, headers={"Content-Type": "application/json"})
        if status not in (200, 201):
            return {"uploaded": False, "error": f"create release failed: {status} {body[:200]!r}"}
        release = json.loads(body)
    release_id = release["id"]
    for asset in release.get("assets") or []:
        if asset.get("name") == name:
            _request(f"{api}/releases/assets/{asset['id']}", token, method="DELETE")
    # Stream the file so a big snapshot never sits in memory on a small instance.
    size = path.stat().st_size
    upload_url = f"/repos/{repo}/releases/{release_id}/assets?name={urllib.parse.quote(name)}"
    conn = http.client.HTTPSConnection("uploads.github.com", 443, timeout=600)
    try:
        conn.putrequest("POST", upload_url)
        for header, value in (
            ("Authorization", f"Bearer {token}"),
            ("Accept", "application/vnd.github+json"),
            ("User-Agent", "euthopiar-scraper"),
            ("Content-Type", "application/gzip"),
            ("Content-Length", str(size)),
        ):
            conn.putheader(header, value)
        conn.endheaders()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                conn.send(chunk)
        response = conn.getresponse()
        status = response.status
        body = response.read()
    finally:
        conn.close()
    if status not in (200, 201):
        return {"uploaded": False, "error": f"upload failed: {status} {body[:200]!r}"}
    asset = json.loads(body)
    return {"uploaded": True, "repo": repo, "tag": tag, "name": name, "bytes": size, "url": asset.get("browser_download_url")}
