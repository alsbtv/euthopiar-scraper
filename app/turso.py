"""Optional Turso (libSQL) support.

When TURSO_URL and TURSO_TOKEN are set, Turso is the source of truth:
  * on startup the local SQLite cache is hydrated from Turso when it is empty;
  * after every scan the index is mirrored (batched upserts) to Turso.
When they are missing the service works with local SQLite only.
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from .db import Database, now_iso

Transport = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]


class TursoError(RuntimeError):
    pass


def encode_arg(value: Any) -> dict[str, Any]:
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return {"type": "text", "value": str(value)}


def encode_stmt(sql: str, args: list[Any] | tuple[Any, ...] | None = None) -> dict[str, Any]:
    return {"sql": sql, "args": [encode_arg(a) for a in (args or [])]}


def decode_value(cell: dict[str, Any]) -> Any:
    ctype = cell.get("type")
    if ctype == "null":
        return None
    value = cell.get("value")
    if ctype == "integer":
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    if ctype == "float":
        try:
            return float(value)
        except (TypeError, ValueError):
            return value
    if ctype == "blob":
        return value
    return value


def decode_result(result: dict[str, Any]) -> dict[str, Any]:
    if "error" in result and result["error"]:
        raise TursoError(str(result["error"].get("message") if isinstance(result["error"], dict) else result["error"]))
    response = result.get("response") or {}
    result_set = response.get("result") or {}
    cols = [c.get("name") for c in result_set.get("cols") or []]
    rows = []
    for row in result_set.get("rows") or []:
        rows.append({cols[i]: decode_value(cell) for i, cell in enumerate(row)})
    affected = result_set.get("affected_row_count", response.get("affected_row_count", 0))
    return {"cols": cols, "rows": rows, "affected_rows": affected}


class TursoClient:
    def __init__(self, url: str, token: str, transport: Transport | None = None, timeout: float = 20.0):
        self.url = url.rstrip("/")
        self.token = token
        self._transport = transport
        self.timeout = timeout

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        endpoint = f"{self.url}{path}"
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        if self._transport is not None:
            return await self._transport(endpoint, self.token, payload)
        import asyncio

        def _send() -> dict[str, Any]:
            from curl_cffi import requests

            response = requests.post(endpoint, json=payload, headers=headers, timeout=self.timeout, impersonate="chrome")
            if response.status_code >= 400:
                raise TursoError(f"Turso HTTP {response.status_code}: {response.text[:200]}")
            return response.json()

        return await asyncio.to_thread(_send)

    async def execute(self, sql: str, args: list[Any] | None = None) -> dict[str, Any]:
        data = await self._post("/v2/pipeline", {"requests": [{"type": "execute", "stmt": encode_stmt(sql, args)}]})
        results = data.get("results") or []
        if not results:
            raise TursoError("empty Turso response")
        return decode_result(results[0])

    async def batch(self, statements: list[tuple[str, list[Any]] | dict[str, Any]]) -> int:
        if not statements:
            return 0
        requests = []
        for stmt in statements:
            if isinstance(stmt, dict):
                requests.append({"type": "execute", "stmt": stmt})
            else:
                requests.append({"type": "execute", "stmt": encode_stmt(stmt[0], stmt[1])})
        data = await self._post("/v2/pipeline", {"requests": requests})
        results = data.get("results") or []
        affected = 0
        for result in results:
            decoded = decode_result(result)
            affected += int(decoded.get("affected_rows") or 0)
        return affected

    async def ping(self) -> bool:
        result = await self.execute("SELECT 1 AS ok")
        rows = result.get("rows") or []
        return bool(rows and rows[0].get("ok") == 1)


ITEM_COLUMNS = [
    "id", "repo_id", "repo_url", "kind", "addon_id", "name", "description", "version", "author",
    "logo", "homepage", "types", "catalogs", "sources", "resources", "meta", "stream_support",
    "catalog_count", "source_count", "status", "error", "filename", "lang", "classification",
    "raw", "first_seen", "last_seen", "updated_at",
]
REPO_COLUMNS = [
    "id", "url", "kind", "name", "category", "discovered_from", "role", "status", "error",
    "http_status", "item_count", "last_scanned_at", "created_at", "updated_at",
]


class TursoMirror:
    """Mirror the local SQLite index to Turso and hydrate an empty cache from Turso."""

    def __init__(self, client: TursoClient | None, batch_size: int = 25):
        self.client = client
        self.batch_size = batch_size

    @property
    def enabled(self) -> bool:
        return self.client is not None

    async def ensure_schema(self) -> None:
        if not self.client:
            return
        from .db import SCHEMA

        statements = [s.strip() for s in SCHEMA.split(";") if s.strip()]
        await self.client.batch([(s, []) for s in statements])

    async def push(self, db: Database) -> dict[str, Any]:
        if not self.client:
            return {"enabled": False}
        data = db.export_data()
        await self.ensure_schema()
        statements: list[tuple[str, list[Any]]] = []
        for repo in data["repos"]:
            cols = ", ".join(REPO_COLUMNS)
            placeholders = ", ".join(["?"] * len(REPO_COLUMNS))
            updates = ", ".join(f"{c}=excluded.{c}" for c in REPO_COLUMNS if c != "id")
            statements.append(
                (
                    f"INSERT INTO repos ({cols}) VALUES ({placeholders}) ON CONFLICT(id) DO UPDATE SET {updates}",
                    [repo.get(c) for c in REPO_COLUMNS],
                )
            )
        cols = ", ".join(ITEM_COLUMNS)
        placeholders = ", ".join(["?"] * len(ITEM_COLUMNS))
        updates = ", ".join(f"{c}=excluded.{c}" for c in ITEM_COLUMNS if c != "id")
        for item in data["items"]:
            args = []
            for col in ITEM_COLUMNS:
                value = item.get(col)
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                if col == "stream_support":
                    value = 1 if value else 0
                args.append(value)
            statements.append(
                (
                    f"INSERT INTO items ({cols}) VALUES ({placeholders}) ON CONFLICT(id) DO UPDATE SET {updates}",
                    args,
                )
            )
        pushed = 0
        for start in range(0, len(statements), self.batch_size):
            pushed += await self.client.batch(statements[start:start + self.batch_size])
        await self.client.batch(
            [("INSERT INTO app_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ["last_push_at", now_iso()])]
        )
        return {"enabled": True, "statements": len(statements), "affected_rows": pushed}

    async def hydrate(self, db: Database) -> dict[str, Any]:
        """Load repos and items from Turso into the local cache when it is empty."""
        if not self.client:
            return {"enabled": False, "hydrated": False}
        if db.count_items() > 0:
            return {"enabled": True, "hydrated": False, "reason": "local cache already populated"}
        repos_result = await self.client.execute(f"SELECT {', '.join(REPO_COLUMNS)} FROM repos")
        items_result = await self.client.execute(f"SELECT {', '.join(ITEM_COLUMNS)} FROM items")
        repos = repos_result.get("rows") or []
        items = items_result.get("rows") or []
        if not repos and not items:
            return {"enabled": True, "hydrated": False, "reason": "Turso is empty"}
        from .snapshot import load_rows_into_db

        result = load_rows_into_db(db, repos, items)
        result["enabled"] = True
        result["hydrated"] = True
        return result
