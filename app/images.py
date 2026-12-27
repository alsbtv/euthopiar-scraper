"""Signed image URLs for a Cloudflare Worker. Render never serves images itself."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any, Callable
from urllib.parse import quote


def sign_image_url(
    image_url: str | None,
    worker_base: str | None,
    secret: str | None,
    ttl: int = 21600,
    clock: Callable[[], float] | None = None,
) -> str | None:
    """Return a signed Worker URL, or the original URL when signing is not configured."""
    if not image_url:
        return None
    if not worker_base or not secret:
        return image_url
    expires = int((clock or time.time)()) + int(ttl)
    value = f"{image_url}|{expires}"
    signature = hmac.new(secret.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{worker_base.rstrip('/')}/img?url={quote(image_url, safe='')}&exp={expires}&sig={signature}"


class ImageSigner:
    def __init__(self, settings: Any, clock: Callable[[], float] | None = None):
        self.settings = settings
        self.clock = clock

    @property
    def enabled(self) -> bool:
        return bool(self.settings.image_worker_url and self.settings.image_signing_secret)

    def sign(self, image_url: str | None) -> str | None:
        return sign_image_url(
            image_url,
            self.settings.image_worker_url,
            self.settings.image_signing_secret,
            self.settings.image_url_ttl,
            self.clock,
        )

    def sign_item(self, item: dict[str, Any]) -> dict[str, Any]:
        for key in ("logo", "poster", "image"):
            if item.get(key):
                item[key] = self.sign(item[key])
        return item
