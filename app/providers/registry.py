"""Registry of the three production sources only: Anikoto, AnimeGG, Akwam."""

from __future__ import annotations

from typing import Any

from .akwam import AkwamProvider
from .anikoto import AnikotoProvider
from .animegg import AnimeGGProvider
from .base import BaseProvider

PROVIDER_NAMES = ("anikoto", "animegg", "akwam")
PROVIDER_CLASSES: dict[str, type[BaseProvider]] = {
    "anikoto": AnikotoProvider,
    "animegg": AnimeGGProvider,
    "akwam": AkwamProvider,
}


def build_providers(http_factory: Any | None = None) -> dict[str, BaseProvider]:
    """Create the production providers. ``http_factory`` is used by tests."""
    providers: dict[str, BaseProvider] = {}
    for name in PROVIDER_NAMES:
        cls = PROVIDER_CLASSES[name]
        http = http_factory(name) if http_factory else None
        providers[name] = cls(http=http, timeout=30.0)
    return providers
