"""Arabic localization helpers: genre dictionary and text checks."""

from __future__ import annotations

import re

_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")


def has_arabic(text: str | None) -> bool:
    return bool(text and _ARABIC_RE.search(text))


# English, Russian and Ukrainian genre names -> Arabic.
GENRE_TRANSLATIONS: dict[str, str] = {
    # English
    "action": "أكشن",
    "adventure": "مغامرة",
    "animation": "رسوم متحركة",
    "anime": "أنمي",
    "comedy": "كوميديا",
    "crime": "جريمة",
    "documentary": "وثائقي",
    "drama": "دراما",
    "family": "عائلي",
    "fantasy": "فانتازيا",
    "history": "تاريخي",
    "horror": "رعب",
    "music": "موسيقى",
    "mystery": "غموض",
    "romance": "رومانسي",
    "science fiction": "خيال علمي",
    "sci-fi": "خيال علمي",
    "short": "قصير",
    "slice of life": "شريحة من الحياة",
    "sport": "رياضة",
    "sports": "رياضة",
    "supernatural": "خارق للطبيعة",
    "thriller": "إثارة",
    "war": "حرب",
    "western": "غربي",
    "biography": "سيرة ذاتية",
    "kids": "أطفال",
    "reality": "واقعي",
    "talk show": "برنامج حواري",
    "news": "أخبار",
    "soap": "دراما",
    "telenovela": "دراما",
    "educational": "تعليمي",
    "game show": "برنامج مسابقات",
    "stand-up": "ستاند أب",
    "concert": "حفلة",
    "characters": "شخصيات",
    "mecha": "ميكا",
    "psychological": "نفسي",
    "school": "مدرسة",
    "shounen": "شونين",
    "shonen": "شونين",
    "seinen": "سينين",
    "shoujo": "شوجو",
    "shojo": "شوجو",
    "josei": "جوسي",
    "isekai": "إيسيكاي",
    "magic": "سحر",
    "military": "عسكري",
    "historical": "تاريخي",
    "demons": "شياطين",
    "vampire": "مصاصي دماء",
    "space": "فضاء",
    "martial arts": "فنون قتالية",
    "super power": "قوى خارقة",
    "harem": "حريم",
    "martial": "فنون قتالية",
    "dementia": "غموض",
    "mind game": "ألعاب ذهنية",
    "police": "شرطة",
    "detective": "تحقيق",
    "food": "طعام",
    "music": "موسيقى",
    "idol": "آيدول",
    "racing": "سباق",
    "survival": "بقاء",
    "mystery": "غموض",
    # Russian
    "боевик": "أكشن",
    "приключения": "مغامرة",
    "комедия": "كوميديا",
    "драма": "دراما",
    "фантастика": "خيال علمي",
    "фэнтези": "فانتازيا",
    "фентези": "فانتازيا",
    "ужасы": "رعب",
    "триллер": "إثارة",
    "детектив": "غموض",
    "мелодрама": "رومانسي",
    "документальный": "وثائقي",
    "семейный": "عائلي",
    "криминал": "جريمة",
    "военный": "عسكري",
    "история": "تاريخي",
    "биография": "سيرة ذاتية",
    "мюзикл": "موسيقي",
    "спорт": "رياضة",
    "аниме": "أنمي",
    "мультфильм": "رسوم متحركة",
    "мультипликация": "رسوم متحركة",
    "детский": "أطفال",
    "реальное тв": "واقعي",
    "ток-шоу": "برنامج حواري",
    "новости": "أخبار",
    "эротика": "للكبار",
    "вестерн": "غربي",
    "нуар": "نوار",
    "концерт": "حفلة",
    "театр": "مسرح",
    "игра": "لعبة",
    "для взрослых": "للكبار",
    "короткометражка": "قصير",
    "короткометражный": "قصير",
    "сериал": "مسلسل",
    "фильм": "فيلم",
    "передача": "برنامج",
    "досуг": "ترفيه",
    "хобби": "هوايات",
    "кулинария": "طبخ",
    "путешествия": "سفر",
    "природа": "طبيعة",
    "наука": "علوم",
    "техника": "تقنية",
    "автомобили": "سيارات",
    "мода": "أزياء",
    "здоровье": "صحة",
    "образование": "تعليم",
    "религия": "دين",
    # Ukrainian
    "пригоди": "مغامرة",
    "жахи": "رعب",
    "фантастика": "خيال علمي",
    "мультфільм": "رسوم متحركة",
    "дитячий": "أطفال",
    "кримінал": "جريمة",
    "військовий": "عسكري",
    "документальний": "وثائقي",
    "мелодрама": "رومانسي",
}


def translate_genre(genre: str) -> str:
    raw = (genre or "").strip()
    if not raw:
        return ""
    if has_arabic(raw):
        return raw
    key = " ".join(raw.lower().replace("_", " ").replace("-", "-").split())
    if key in GENRE_TRANSLATIONS:
        return GENRE_TRANSLATIONS[key]
    key_alt = key.replace("-", " ")
    if key_alt in GENRE_TRANSLATIONS:
        return GENRE_TRANSLATIONS[key_alt]
    return raw


def translate_genres(genres: list[str] | None) -> list[str]:
    """Translate a list of genre names to Arabic and remove duplicates."""
    out: list[str] = []
    seen: set[str] = set()
    for genre in genres or []:
        value = translate_genre(str(genre))
        if not value:
            continue
        folded = value.strip().lower()
        if folded in seen:
            continue
        seen.add(folded)
        out.append(value)
    return out
