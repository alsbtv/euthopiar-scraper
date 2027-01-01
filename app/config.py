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
DEFAULT_SNAPSHOT_PATH = Path(__file__).resolve().parent / "data" / "snapshot.json.gz"
DEFAULT_CACHE_SNAPSHOT_PATH = Path(__file__).resolve().parent / "data" / "cache_snapshot.json.gz"


@dataclass
class Settings:
    """Runtime configuration. Every field can be set from the environment."""

    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "./data")))
    db_path: Path | None = None
    export_path: Path | None = None
    sources_path: Path = field(
        default_factory=lambda: Path(os.getenv("SOURCES_PATH", str(DEFAULT_SOURCES_PATH)))
    )
    snapshot_path: Path = field(
        default_factory=lambda: Path(os.getenv("SNAPSHOT_PATH", str(DEFAULT_SNAPSHOT_PATH)))
    )
    cache_snapshot_path: Path = field(
        default_factory=lambda: Path(os.getenv("CACHE_SNAPSHOT_PATH", str(DEFAULT_CACHE_SNAPSHOT_PATH)))
    )

    # Cache & network
    cache_ttl: int = field(default_factory=lambda: _int("CACHE_TTL_SECONDS", 6 * 3600))
    timeout: float = field(default_factory=lambda: _float("REQUEST_TIMEOUT_SECONDS", 20.0))
    max_retries: int = field(default_factory=lambda: _int("MAX_RETRIES", 3))
    backoff_base: float = field(default_factory=lambda: _float("BACKOFF_BASE_SECONDS", 1.0))
    impersonate: str = field(default_factory=lambda: os.getenv("CURL_IMPERSONATE", "chrome"))
    proxy: str | None = field(default_factory=lambda: os.getenv("SCRAPER_PROXY") or None)
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    # Scan behaviour. Server cron is disabled by default: scheduling runs in GitHub Actions.
    concurrency: int = field(
        default_factory=lambda: max(1, min(50, _int("SCAN_CONCURRENCY", 20)))
    )
    scan_interval: int = field(default_factory=lambda: _int("SCAN_INTERVAL_SECONDS", 6 * 3600))
    background_scan: bool = field(
        default_factory=lambda: _bool("BACKGROUND_SCAN_ENABLED", False)
    )
    auto_scan_on_start: bool = field(
        default_factory=lambda: _bool("AUTO_SCAN_ON_START", False)
    )
    discovery_enabled: bool = field(
        default_factory=lambda: _bool("DISCOVERY_ENABLED", True)
    )
    max_discovered: int = field(
        default_factory=lambda: _int("MAX_DISCOVERED_REPOS", 3000)
    )

    # Admin / secrets (all optional; a missing key only disables its endpoint)
    admin_api_key: str | None = field(default_factory=lambda: os.getenv("ADMIN_API_KEY") or None)
    deepseek_api_key: str | None = field(default_factory=lambda: os.getenv("DEEPSEEK_API_KEY") or None)
    deepseek_token: str | None = field(default_factory=lambda: os.getenv("DEEPSEEK_TOKEN") or None)
    assistant_timeout: float = field(default_factory=lambda: _float("ASSISTANT_TIMEOUT_SECONDS", 10.0))
    translate_enabled: bool = field(default_factory=lambda: _bool("TRANSLATE_ENABLED", True))
    deepseek_base_url: str = field(
        default_factory=lambda: os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    )
    deepseek_model: str = field(default_factory=lambda: os.getenv("DEEPSEEK_MODEL", "deepseek-chat"))

    # Turso (source of truth when both are set; local SQLite stays as cache)
    turso_url: str | None = field(default_factory=lambda: os.getenv("TURSO_URL") or None)
    turso_token: str | None = field(default_factory=lambda: os.getenv("TURSO_TOKEN") or None)

    # Cloudflare Worker signed images (Render never serves images)
    image_worker_url: str | None = field(
        default_factory=lambda: (os.getenv("IMAGE_WORKER_URL") or "").rstrip("/") or None
    )
    image_signing_secret: str | None = field(
        default_factory=lambda: os.getenv("IMAGE_SIGNING_SECRET") or None
    )
    image_url_ttl: int = field(default_factory=lambda: _int("IMAGE_URL_TTL_SECONDS", 6 * 3600))

    # Unified catalog cache (every indexed addon contributes real works/episodes)
    cache_worker_enabled: bool = field(default_factory=lambda: _bool("CACHE_WORKER_ENABLED", True))
    cache_keep_warm: bool = field(default_factory=lambda: _bool("CACHE_KEEP_WARM", True))
    cache_concurrency: int = field(default_factory=lambda: max(1, min(64, _int("CACHE_CONCURRENCY", 48))))
    cache_task_timeout: float = field(default_factory=lambda: _float("CACHE_TASK_TIMEOUT_SECONDS", 12.0))
    cache_max_attempts: int = field(default_factory=lambda: max(1, _int("CACHE_MAX_ATTEMPTS", 3)))
    cache_meta_budget: int = field(default_factory=lambda: max(0, _int("CACHE_META_BUDGET", 300)))
    cache_max_skip: int = field(default_factory=lambda: max(0, _int("CACHE_MAX_SKIP", 200000)))
    cache_autosave_every: int = field(default_factory=lambda: max(0, _int("CACHE_AUTOSAVE_EVERY", 5000)))
    cache_autosave_enabled: bool = field(default_factory=lambda: _bool("CACHE_AUTOSAVE_ENABLED", True))
    cache_snapshot_url: str | None = field(default_factory=lambda: os.getenv("CACHE_SNAPSHOT_URL") or None)

    # Production sources & resolver
    providers_enabled: bool = field(default_factory=lambda: _bool("PROVIDERS_ENABLED", True))

    # Assistant v2 model providers (optional; missing key disables that provider)
    gemini_api_key: str | None = field(default_factory=lambda: os.getenv("GEMINI_API_KEY") or None)
    gemini_base_url: str = field(default_factory=lambda: os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/"))
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-2.0-flash"))
    groq_api_key: str | None = field(default_factory=lambda: os.getenv("GROQ_API_KEY") or None)
    groq_base_url: str = field(default_factory=lambda: os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/"))
    groq_model: str = field(default_factory=lambda: os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"))
    openrouter_api_key: str | None = field(default_factory=lambda: os.getenv("OPENROUTER_API_KEY") or None)
    openrouter_base_url: str = field(default_factory=lambda: os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/"))
    openrouter_model: str = field(default_factory=lambda: os.getenv("OPENROUTER_MODEL", "deepseek/deepseek-chat"))

    # App shared key (protects /browser/execute)
    app_shared_key: str | None = field(default_factory=lambda: os.getenv("APP_SHARED_KEY") or None)

    # Obscura browser
    obscura_bin: str | None = field(default_factory=lambda: os.getenv("OBSCURA_BIN") or None)
    obscura_mcp_port: int = field(default_factory=lambda: _int("OBSCURA_MCP_PORT", 3099))
    provider_timeout: float = field(default_factory=lambda: _float("PROVIDER_TIMEOUT_SECONDS", 15.0))
    resolver_ttl: int = field(default_factory=lambda: _int("RESOLVER_TTL_SECONDS", 600))
    schedule_ttl: int = field(default_factory=lambda: _int("SCHEDULE_TTL_SECONDS", 3600))

    @property
    def turso_enabled(self) -> bool:
        return bool(self.turso_url and self.turso_token)

    @property
    def assistant_enabled(self) -> bool:
        # Always enabled: free keyless providers + local index fallback.
        return True

    @property
    def images_enabled(self) -> bool:
        return bool(self.image_worker_url and self.image_signing_secret)

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        self.db_path = Path(self.db_path) if self.db_path else self.data_dir / "scraper.db"
        self.export_path = (
            Path(self.export_path) if self.export_path else self.data_dir / "index.json"
        )
        self.sources_path = Path(self.sources_path)
        self.snapshot_path = Path(self.snapshot_path)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.export_path.parent.mkdir(parents=True, exist_ok=True)
