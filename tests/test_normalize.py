from app.normalize import (
    canonical_episode,
    format_episode_label,
    normalize_arabic,
    normalize_title,
    parse_season_episode,
    parse_title,
    title_key,
)


def test_parse_common_season_episode_patterns():
    assert parse_season_episode("Solo Leveling S02E05") == (2, 5.0)
    assert parse_season_episode("One Piece 1x1080") == (1, 1080.0)
    assert parse_season_episode("Season 3 Episode 12") == (3, 12.0)
    assert parse_season_episode("Show Episode 07") == (None, 7.0)
    assert parse_season_episode("/watch/one-piece-odmau/ep-18") == (None, 18.0)
    assert parse_season_episode("Anime Episode 12.5") == (None, 12.5)


def test_parse_arabic_season_episode():
    assert parse_season_episode("الموسم الثاني الحلقة 12") == (2, 12.0)
    assert parse_season_episode("مسلسل عربي الموسم 3 الحلقة 5") == (3, 5.0)
    assert parse_season_episode("الحلقة 7") == (None, 7.0)
    assert parse_season_episode("الحلقة الاولى") == (None, 1.0)
    assert parse_season_episode("الموسم الأول الحلقة ٣") == (1, 3.0)


def test_normalize_arabic_variants_match():
    assert normalize_title("أُنمي") == normalize_title("انمي")
    assert normalize_title("مدرسة") == normalize_title("مدرسه")
    assert normalize_title("على") == normalize_title("علي")
    assert normalize_title("Anime  Season 2") == "anime season 2"
    assert normalize_arabic("١٢٣") == "123"


def test_parse_title_strips_episode_tail_and_keys():
    parsed = parse_title("One Piece - Episode 12 [SUB]")
    assert parsed.title == "One Piece"
    assert parsed.episode == 12.0
    assert title_key("One Piece", 1, 12) == title_key("one  piece", None, 12.0)
    assert title_key("One Piece", 1, 12) != title_key("One Piece", 2, 12)


def test_episode_labels_and_canonical():
    assert format_episode_label(1, 1.0) == "S01E01"
    assert format_episode_label(2, 12.5) == "S02E12.5"
    assert canonical_episode(3, "S01E03", season=None)["label"] == "S01E03"
    assert canonical_episode(None, "Season 2 Episode 9") == {"season": 2, "episode": 9.0, "label": "S02E09"}
    assert canonical_episode(5, "الموسم الثاني")["label"] == "S02E05"
    assert canonical_episode(4, "x", season=3)["label"] == "S03E04"
