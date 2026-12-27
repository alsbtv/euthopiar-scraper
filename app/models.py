from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ParsedItem:
    """One addon / scraper / extension / extractor in normalized form."""

    kind: str
    addon_id: str
    name: str
    description: str = ""
    version: str = ""
    author: str = ""
    logo: str = ""
    homepage: str = ""
    types: list[str] = field(default_factory=list)
    catalogs: list[dict[str, Any]] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    resources: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    stream_support: bool = False
    filename: str = ""
    lang: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def catalog_count(self) -> int:
        return len(self.catalogs)

    @property
    def source_count(self) -> int:
        return len(self.sources)


@dataclass
class FetchResult:
    url: str
    ok: bool = False
    status_code: int = 0
    text: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    content_type: str = ""
    from_cache: bool = False
    needs_proxy: bool = False
    error: str = ""
    attempts: int = 0


@dataclass
class ParseOutcome:
    kind: str
    items: list[ParsedItem] = field(default_factory=list)
    derived_urls: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
