from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


DEFAULT_SOURCES_PATH = Path(__file__).resolve().parent / "data" / "sources.json"


@dataclass
class Settings:
    """Runtime configuration. Every field can be set from the environment."""

    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "./data")))
    db_path: Path | None = None
    export_path: Path | None = None
    sources_path: Path = field(
        default_factory=lambda: Path(os.getenv("SOURCES_PATH", str(DEFAULT_SOURCES_PATH)))
    )

    # Cache & network
    cache_ttl: int = field(default_factory=lambda: _int("CACHE_TTL_SECONDS", 6 * 3600))
    timeout: float = field(default_factory=lambda: _float("REQUEST_TIMEOUT_SECONDS", 20.0))
    max_retries: int = field(default_factory=lambda: _int("MAX_RETRIES", 3))
    backoff_base: float = field(default_factory=lambda: _float("BACKOFF_BASE_SECONDS", 1.0))
    impersonate: str = field(default_factory=lambda: os.getenv("CURL_IMPERSONATE", "chrome"))
    proxy: str | None = field(default_factory=lambda: os.getenv("SCRAPER_PROXY") or None)
    enable_browser_fallback: bool = field(
        default_factory=lambda: _bool("ENABLE_BROWSER_FALLBACK", False)
    )
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    # Scan behaviour
    concurrency: int = field(
        default_factory=lambda: max(1, min(50, _int("SCAN_CONCURRENCY", 20)))
    )
    scan_interval: int = field(default_factory=lambda: _int("SCAN_INTERVAL_SECONDS", 6 * 3600))
    background_scan: bool = field(
        default_factory=lambda: _bool("BACKGROUND_SCAN_ENABLED", True)
    )
    auto_scan_on_start: bool = field(
        default_factory=lambda: _bool("AUTO_SCAN_ON_START", True)
    )
    discovery_enabled: bool = field(
        default_factory=lambda: _bool("DISCOVERY_ENABLED", True)
    )
    max_discovered: int = field(
        default_factory=lambda: _int("MAX_DISCOVERED_REPOS", 3000)
    )

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        self.db_path = Path(self.db_path) if self.db_path else self.data_dir / "scraper.db"
        self.export_path = (
            Path(self.export_path) if self.export_path else self.data_dir / "index.json"
        )
        self.sources_path = Path(self.sources_path)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.export_path.parent.mkdir(parents=True, exist_ok=True)
