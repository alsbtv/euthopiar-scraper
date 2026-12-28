from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import Settings
from app.db import Database
from app.models import FetchResult


class FakeFetcher:
    """Deterministic in-memory fetcher for tests."""

    def __init__(self, responses):
        self.responses = responses
        self.calls: list[str] = []
        self.closed = False

    async def fetch(self, url: str, force: bool = False) -> FetchResult:
        self.calls.append(url)
        value = self.responses.get(url)
        if value is None:
            return FetchResult(url=url, ok=False, status_code=404, error="HTTP 404 error", attempts=1)
        if isinstance(value, FetchResult):
            return value
        if callable(value):
            return value(url)
        status, text, content_type = value
        return FetchResult(
            url=url,
            ok=200 <= status < 300,
            status_code=status,
            text=text,
            headers={"content-type": content_type},
            content_type=content_type,
            error="" if 200 <= status < 300 else f"HTTP {status} error",
            attempts=1,
        )

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def make_settings(tmp_path: Path):
    def _make(sources: list[dict] | None = None, **overrides) -> Settings:
        sources_path = tmp_path / "sources.json"
        if sources is not None:
            sources_path.write_text(json.dumps({"sources": sources}), encoding="utf-8")
        else:
            sources_path.write_text(json.dumps({"sources": []}), encoding="utf-8")
        defaults = dict(
            data_dir=tmp_path / "data",
            sources_path=sources_path,
            snapshot_path=tmp_path / "no-snapshot.json.gz",
            cache_snapshot_path=tmp_path / "no-cache-snapshot.json.gz",
            background_scan=False,
            auto_scan_on_start=False,
            providers_enabled=False,
            translate_enabled=False,
            max_retries=1,
            backoff_base=0.0,
            concurrency=4,
        )
        defaults.update(overrides)
        return Settings(**defaults)

    return _make


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / "test.db")
    yield database
    database.close()
