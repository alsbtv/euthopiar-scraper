"""Pydantic response/request models that document the API contract in OpenAPI."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


# ----------------------------------------------------------------- health/stats

class HealthResponse(BaseModel):
    status: str = Field(examples=["ok"])
    service: str = "euthopiar-scraper"
    version: str
    time: str
    database: bool
    scan_running: bool


class ScanRequest(BaseModel):
    force: bool = Field(default=False, description="Ignore cached responses and fetch fresh copies")
    include_discovery: bool | None = Field(default=None, description="Override DISCOVERY_ENABLED for this scan")


class ScanStartResponse(BaseModel):
    scan_id: str
    status: str = Field(examples=["running"])
    already_running: bool = False


class StatsResponse(BaseModel):
    repos_total: int
    repos_by_status: dict[str, int]
    repos_by_kind: dict[str, int]
    repos_by_category: dict[str, int]
    items_total: int
    items_by_kind: dict[str, int]
    items_by_status: dict[str, int]
    classifications: dict[str, int] = Field(default_factory=dict)
    catalogs_total: int
    viewing_sources_total: int
    stream_addons_total: int
    scans_total: int
    latest_scan: dict[str, Any] | None = None
    top_repos: list[dict[str, Any]] = Field(default_factory=list)
    scan_running: bool = False
    progress_percent: float = 0.0


# ------------------------------------------------------------------- registry

class AddonItem(BaseModel):
    id: str
    repo_id: str
    repo_url: str
    kind: str = Field(description="stremio | js_scraper | aniyomi | extractor")
    classification: str = Field(description="js | kotlin | extractor | dead")
    addon_id: str
    name: str
    description: str = ""
    version: str = ""
    author: str = ""
    logo: str = ""
    homepage: str = ""
    types: list[str] = Field(default_factory=list)
    catalogs: list[dict[str, Any]] = Field(default_factory=list)
    sources: list[dict[str, Any]] = Field(default_factory=list)
    resources: list[dict[str, Any]] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)
    stream_support: bool = False
    catalog_count: int = 0
    source_count: int = 0
    status: str = "ok"
    error: str | None = None
    filename: str = ""
    lang: str = ""
    repo: dict[str, Any] | None = None


class AddonsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[dict[str, Any]]


# --------------------------------------------------------------------- content

class MediaCard(BaseModel):
    id: str = Field(description="Title id, for example anikoto:watch/one-room-fcurj")
    source: str
    source_name: str = ""
    title: str
    poster: str | None = None
    description: str = ""
    type: str = Field(default="anime", description="anime | movie | series")
    url: str = ""
    lang: str = ""
    title_ar: str = Field(default="", description="Arabic title from AniList/Jikan/Kitsu (when available)")
    overview_ar: str = Field(default="", description="Arabic overview from AniList/Jikan/Kitsu (when available)")
    score: float | None = Field(default=None, description="Rating score (0-100) from AniList/Jikan/Kitsu")
    genres: list[str] = Field(default_factory=list, description="Arabic genres when available")


class ProviderStatus(BaseModel):
    provider: str
    ok: bool
    count: int = 0
    error: str | None = None


class HomeSection(BaseModel):
    id: str
    title: str
    items: list[MediaCard]


class HomeResponse(BaseModel):
    sections: list[HomeSection]
    providers_status: list[ProviderStatus]
    generated_at: str


class EpisodeItem(BaseModel):
    source: str
    number: float | None = None
    season: int = 1
    title: str = ""
    label: str = Field(examples=["S01E01"])
    url: str = Field(description="Episode reference to pass to /resolve or /subtitles")
    source_url: str = ""


class TitleDetail(BaseModel):
    id: str
    source: str
    source_name: str = ""
    title: str
    description: str = ""
    poster: str | None = None
    genres: list[str] = Field(default_factory=list)
    status: str = "unknown"
    year: int | None = None
    type: str = "anime"
    url: str = ""
    episodes: list[EpisodeItem] = Field(default_factory=list)
    title_ar: str = Field(default="", description="Arabic title from AniList/Jikan/Kitsu (when available)")
    overview_ar: str = Field(default="", description="Arabic overview from AniList/Jikan/Kitsu (when available)")
    score: float | None = Field(default=None, description="Rating score (0-100) from AniList/Jikan/Kitsu")


class SearchResponse(BaseModel):
    query: str
    results: list[MediaCard] = Field(default_factory=list, description="Title results from the three production sources")
    results_total: int = Field(default=0, description="Number of title results from the production sources")
    providers_status: list[ProviderStatus] = Field(default_factory=list)
    total: int = Field(default=0, description="Number of indexed addon matches")
    items: list[dict[str, Any]] = Field(default_factory=list, description="Indexed addon matches (registry)")
    limit: int = 20
    offset: int = 0


# -------------------------------------------------------------------- resolver

class ResolveSource(BaseModel):
    url: str
    type: str | None = None
    quality: str | None = None
    server: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    bytes_per_sec: float | None = None
    playable: bool = True
    ssl_ok: bool | None = None
    alternative: str | None = None


class ResolveRequest(BaseModel):
    source: str | None = Field(default=None, description="Preferred source: anikoto | animegg | akwam")
    url: str | None = Field(default=None, description="Episode reference (from /title/{id} episodes), for example anikoto:watch/one-room-fcurj/ep-1")
    title: str | None = Field(default=None, description="Title to search when no episode url is given")
    season: int | None = None
    episode: float | None = None
    providers: list[str] | None = Field(default=None, description="Extra sources for the fallback chain")
    preferred_quality: str | None = Field(default=None, examples=["1080p"])
    year: int | None = Field(default=None, description="Optional release year hint")
    type: str | None = Field(default=None, description="Optional media type hint: movie | series | anime")
    media_type: str | None = Field(default=None, description="Alias for type")


class ResolveAttempt(BaseModel):
    stage: str = Field(description="provider | link")
    provider: str | None = None
    quality: str | None = None
    type: str | None = None
    server: str | None = None
    ok: bool
    skipped: bool = Field(default=False, description="True when the provider was skipped because the episode reference belongs to another source")
    error: str | None = None


class ResolveResponse(BaseModel):
    ok: bool
    type: str | None = Field(default=None, description="hls | mp4 | dash | webm | embed | youtube | direct")
    url: str | None = Field(default=None, description="Short-lived resolved link; never stored permanently")
    player: str | None = Field(default=None, description="media3 for direct links; webview only for embed/youtube")
    quality: str | None = None
    source: str | None = None
    server: str | None = None
    label: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    bytes_per_sec: float | None = None
    content_type: str | None = None
    sources: list[ResolveSource] = Field(default_factory=list)
    attempts: list[ResolveAttempt] = Field(default_factory=list)
    expires_in: int | None = None
    cached: bool = False
    elapsed_ms: int | None = None
    retry_after: int | None = None
    error: str | None = None
    reason: str | None = None


# ------------------------------------------------------------------- subtitles

class SubtitleTrack(BaseModel):
    url: str
    lang: str = ""
    label: str = ""
    source: str = ""
    headers: dict[str, str] = Field(default_factory=dict)


class SubtitlesResponse(BaseModel):
    tracks: list[SubtitleTrack] = Field(default_factory=list)
    by_source: dict[str, list[SubtitleTrack]] = Field(default_factory=dict)
    note: str = ""
    cached: bool = False


# -------------------------------------------------------------------- schedule

class ScheduleItem(BaseModel):
    title: str
    episode: int | float | None = None
    airing_at: str | None = None
    poster: str | None = None
    url: str | None = None
    source: str = ""


class ScheduleDay(BaseModel):
    date: str
    items: list[ScheduleItem]


class ScheduleResponse(BaseModel):
    source: str = Field(description="anilist | fallback")
    days: list[ScheduleDay] = Field(default_factory=list)
    total: int = 0
    error: str | None = None
    cached: bool = False
    generated_at: str | None = None


# ------------------------------------------------------------------- assistant

class AssistantTurn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str


class AssistantMessage(BaseModel):
    role: str = Field(pattern="^(user|assistant|tool)$")
    content: str = ""
    tool_call_id: str | None = None
    name: str | None = None


class AssistantTool(BaseModel):
    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)


class AssistantRequest(BaseModel):
    # Backward-compatible shape.
    message: str | None = Field(default=None, max_length=4000)
    history: list[AssistantTurn] = Field(default_factory=list, max_length=20)
    # New contract shape.
    messages: list[AssistantMessage] = Field(default_factory=list)
    tools: list[AssistantTool] = Field(default_factory=list)
    context: dict[str, Any] | None = None
    api_key: str | None = None


class AssistantResponse(BaseModel):
    reply: str = ""
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    model: str = ""
    provider: str = Field(default="", description="Provider that produced the reply")
    usage: dict[str, Any] = Field(default_factory=dict)
    disabled: bool = False
    fallback_errors: list[str] = Field(default_factory=list)


# ----------------------------------------------------------------------- admin

class AdminSyncRequest(BaseModel):
    force: bool = False
    include_discovery: bool | None = None


class AdminSyncResponse(BaseModel):
    job: str = "sync"
    scan_id: str
    status: str
    already_running: bool = False
    started_at: str | None = None
