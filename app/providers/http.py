"""Shared HTTP helper for production providers (curl_cffi only, no browser)."""

from __future__ import annotations

from urllib.parse import quote


def _header_safe(value: str) -> str:
    """HTTP header values must be latin-1; percent-encode non-ASCII URLs (Arabic paths)."""
    try:
        value.encode("latin-1")
        return value
    except UnicodeEncodeError:
        return quote(value, safe=":/?&=#%[]@!$&'()*+,;~-._")


class ProviderError(RuntimeError):
    """A provider call failed. The message is a short, user-safe reason."""


class ProviderBlocked(ProviderError):
    """The provider site blocked the request (anti-bot challenge / HTTP 403)."""


CHALLENGE_MARKERS = (
    "just a moment",
    "cf-chl",
    "challenge-platform",
    "attention required",
    "verify you are human",
    "enable javascript and cookies to continue",
    "captcha",
    "checking your browser",
)


def looks_blocked(status: int, text: str) -> bool:
    if status not in (403, 429, 503, 520, 521, 522, 524):
        return False
    lower = (text or "")[:20000].lower()
    return any(marker in lower for marker in CHALLENGE_MARKERS) or status == 403


class HttpClient:
    """Synchronous curl_cffi client with Chrome impersonation."""

    def __init__(self, timeout: float = 15.0, impersonate: str = "chrome", proxy: str | None = None):
        self.timeout = timeout
        self.impersonate = impersonate
        self.proxy = proxy
        self._session = None

    def _ensure_session(self):
        if self._session is None:
            from curl_cffi import requests

            self._session = requests.Session(impersonate=self.impersonate)
        return self._session

    def get(self, url: str, headers: dict[str, str] | None = None) -> tuple[int, str, str]:
        session = self._ensure_session()
        default_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        }
        if headers:
            default_headers.update({k: _header_safe(str(v)) for k, v in headers.items()})
        default_headers = {k: _header_safe(str(v)) for k, v in default_headers.items()}
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        response = session.get(
            url, headers=default_headers, timeout=self.timeout, allow_redirects=True, proxies=proxies
        )
        return int(response.status_code), response.text or "", str(response.url)

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None
