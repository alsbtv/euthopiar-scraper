"""Season / episode normalization for titles, search results and episodes."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_ARABIC_DIACRITICS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_ARABIC_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

_ARABIC_SEASONS = {
    "الاول": 1, "الأول": 1, "اول": 1, "أول": 1,
    "الثاني": 2, "الثانى": 2, "ثاني": 2,
    "الثالث": 3, "ثالث": 3,
    "الرابع": 4, "رابع": 4,
    "الخامس": 5, "خامس": 5,
    "السادس": 6, "سادس": 6,
    "السابع": 7, "سابع": 7,
    "الثامن": 8, "ثامن": 8,
    "التاسع": 9, "تاسع": 9,
    "العاشر": 10, "عاشر": 10,
}

_SXXEYY = re.compile(r"\bS\s*0*(\d{1,2})\s*[.\-_ ]?\s*E\s*0*(\d{1,4})\b", re.IGNORECASE)
_NXNN = re.compile(r"\b0*(\d{1,2})\s*x\s*0*(\d{1,4})\b", re.IGNORECASE)
_SEASON_WORD = re.compile(r"\b(?:season|series|s)\s*0*(\d{1,2})\b", re.IGNORECASE)
_EPISODE_WORD = re.compile(r"\b(?:episode|ep|e)\s*[.\-_ ]?\s*0*(\d{1,4})(?:\.(\d+))?\b", re.IGNORECASE)
_AR_SEASON = re.compile(r"(?:الموسم|موسم)\s*([^\s\d]+|\d{1,2})")
_AR_EPISODE = re.compile(r"(?:الحلقه|حلقه)\s*0*(\d{1,4})")
_AR_EPISODE_WORD = re.compile(r"الحلقه\s*(الاولي|الاخيره)")
_EP_MARKER = re.compile(r"/ep-?0*(\d{1,4})\b|[-_ ]episode[-_ ]?0*(\d{1,4})\b", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedTitle:
    title: str
    season: int | None = None
    episode: float | None = None

    def key(self) -> str:
        return title_key(self.title, self.season, self.episode)


def normalize_arabic(text: str) -> str:
    """Fold Arabic spelling variants (hamza, teh marbuta, ya, diacritics) and digits."""
    text = _ARABIC_DIACRITICS.sub("", text or "")
    text = text.translate(_ARABIC_INDIC)
    text = re.sub("[إأآٱ]", "ا", text)
    text = text.replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و").replace("ئ", "ي")
    text = unicodedata.normalize("NFKC", text)
    return text


def normalize_title(text: str) -> str:
    text = normalize_arabic(text).lower()
    text = re.sub(r"[^\w\u0600-\u06FF]+", " ", text)
    return " ".join(text.split())


def _strip_episode_tail(title: str) -> str:
    patterns = [
        r"\s*[-|–]\s*(?:episode|ep|الحلقة|حلقة)\s*\.?\s*\d+.*$",
        r"\s*\(\s*(?:sub|dub|raw)\s*\)\s*$",
        r"\s*\[\s*(?:sub|dub|raw)\s*\]\s*$",
    ]
    out = title
    for pattern in patterns:
        out = re.sub(pattern, "", out, flags=re.IGNORECASE)
    return out.strip(" -|–:")


def parse_season_episode(text: str) -> tuple[int | None, float | None]:
    """Parse season/episode numbers from a title, filename or URL."""
    if not text:
        return None, None
    raw = text.translate(_ARABIC_INDIC)
    folded = normalize_arabic(raw)

    season: int | None = None
    episode: float | None = None

    m = _SXXEYY.search(raw)
    if m:
        season, episode = int(m.group(1)), float(m.group(2))
        return season, episode

    m = _NXNN.search(raw)
    if m:
        season, episode = int(m.group(1)), float(m.group(2))
        return season, episode

    m = _SEASON_WORD.search(raw)
    if m:
        season = int(m.group(1))

    m = _EPISODE_WORD.search(raw)
    if m:
        episode = float(f"{m.group(1)}.{m.group(2)}") if m.group(2) else float(m.group(1))

    m = _AR_SEASON.search(folded)
    if m:
        token = m.group(1)
        if token.isdigit():
            season = int(token)
        elif token in _ARABIC_SEASONS:
            season = _ARABIC_SEASONS[token]

    if episode is None:
        m = _AR_EPISODE.search(folded)
        if m:
            episode = float(m.group(1))
    if episode is None:
        m = _AR_EPISODE_WORD.search(folded)
        if m:
            episode = 1.0 if m.group(1) == "الاولي" else None
    if episode is None:
        m = _EP_MARKER.search(raw)
        if m:
            episode = float(m.group(1) or m.group(2))

    return season, episode



_QUALITY_SUFFIX = re.compile(
    r"\s+-\s+[^-()]*(?:EN|CZ|SK)[^-()]*-\s*\(\d{4}\)\s*$", re.IGNORECASE
)
_ALT_TITLE = re.compile(r"^.*?\s+-\s+\(([^()]+)\)\s*(?:-\s*.*)?$")


def clean_display_title(title: str) -> str:
    """Strip source-site suffixes such as " - CZ - (1994)" and use the Latin title.

    Addons often send row titles like
    "Kmotr - (The Godfather) - CZ - (1972)". The display title becomes
    "The Godfather"; titles without such suffixes are returned unchanged.
    """
    text = (title or "").strip()
    if not text:
        return text
    cleaned = _QUALITY_SUFFIX.sub("", text).strip()
    match = _ALT_TITLE.match(cleaned)
    if match:
        candidate = match.group(1).strip()
        if len(candidate) >= 2:
            cleaned = candidate
    return cleaned.strip(" -")


def parse_title(text: str) -> ParsedTitle:
    season, episode = parse_season_episode(text or "")
    clean = _strip_episode_tail(text or "")
    return ParsedTitle(title=clean.strip(), season=season, episode=episode)


def season_key(season: int | None) -> int:
    return int(season) if season and int(season) > 0 else 1


def episode_key(season: int | None, episode: float | None) -> tuple[int, float]:
    if episode is None:
        return season_key(season), 0.0
    return season_key(season), float(episode)


def format_episode(number: float | int | None) -> str:
    if number is None:
        return ""
    value = float(number)
    if value.is_integer():
        return str(int(value))
    return f"{value:g}"


def format_episode_label(season: int | None, episode: float | None) -> str:
    s = season_key(season)
    ep = format_episode(episode)
    if not ep:
        return f"S{s:02d}"
    return f"S{s:02d}E{int(float(ep)):02d}" if float(ep).is_integer() else f"S{s:02d}E{ep}"


def title_key(title: str, season: int | None = None, episode: float | None = None) -> str:
    s, e = episode_key(season, episode)
    return f"{normalize_title(title)}|s{s}|e{format_episode(e)}"


def strict_title_match(requested: str, candidate: str) -> bool:
    """Return True only when the candidate title is the same work as requested.

    Titles are normalized (lower case, no diacritics/punctuation). A candidate is
    accepted when it is identical to the request, or when it starts with the
    request and the remaining words do not change the work (no digits, no
    franchise-changing words such as Boruto/Generations/Shippuden).
    """
    wanted = normalize_title(requested or "")
    found = normalize_title(candidate or "")
    if not wanted or not found:
        return False
    if found == wanted:
        return True
    if not found.startswith(wanted + " "):
        return False
    extra = found[len(wanted):].strip()
    if not extra:
        return True
    if any(ch.isdigit() for ch in extra):
        return False
    bad = {
        "boruto", "generations", "shippuden", "shippuuden", "next", "ultimate",
        "part", "season", "movie", "film", "ova", "special", "remake", "reboot",
    }
    tokens = extra.split()
    if any(token in bad for token in tokens):
        return False
    # A short subtitle is tolerated, but not a different work name.
    return len(tokens) <= 2


def canonical_episode(
    raw_episode: float | int | None,
    title: str = "",
    season: int | None = None,
) -> dict[str, object]:
    """Normalize an episode number plus optional title into a season/episode label."""
    parsed_season, parsed_episode = parse_season_episode(title or "")
    if raw_episode is not None:
        number: float | None = float(raw_episode)
    else:
        number = parsed_episode
    if season is not None:
        final_season = int(season)
    elif parsed_season is not None:
        final_season = int(parsed_season)
    else:
        final_season = 1
    return {
        "season": final_season,
        "episode": number,
        "label": format_episode_label(final_season, number),
    }
