"""Season-range parsing for Audio Vault TV voice downloads.

Ashley, 2026-12-01: asking Samantha to download a show only
downloaded one season, usually season 1. She wants to be able to
say, for example, "download Young Sheldon season two through
six" and get seasons 2, 3, 4, 5 and 6 in one go.

This module is pure text — no wx, no network, no files — so it
can be tested headlessly. main.py imports it and uses it in
_pick_best_voice_result, _exact_show_results and the voice
download path.

Supported phrases (digits or word numbers, one through twenty):
    "Young Sheldon season 2 through 6"
    "Young Sheldon seasons 2 to 6"
    "Young Sheldon season two through six"
    "Young Sheldon season 2-6"
    "Young Sheldon season 2 thru 6"
    "Young Sheldon seasons 2 and 6"
A single season still works as before:
    "Young Sheldon season 2" / "Young Sheldon season two"
A show with no season named is unchanged: no range, no single
season, so the old behaviour (season 1 first) applies.
"""

import re

_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20,
}

# One season number, as digits ("2", "02") or as a word ("two").
_NUMBER = r"(?:\d{1,2}|" + "|".join(_WORD_NUMBERS) + r")"

# "through", "thru", "to", "and", or a hyphen / dash between two
# season numbers. "to" and "and" are only separators here because
# they sit between two season numbers after the word "season".
_SEPARATOR = r"(?:through|thru|to|and|-|–|—)"

_RANGE_RE = re.compile(
    r"\bseasons?\s+(" + _NUMBER + r")\s*"
    + _SEPARATOR + r"\s*(" + _NUMBER + r")\b",
    re.IGNORECASE,
)

_SINGLE_RE = re.compile(
    r"\bseasons?\s+(" + _NUMBER + r")\b",
    re.IGNORECASE,
)

_TITLE_SEASON_RE = re.compile(
    r"\bseason\s+0*(\d+)\b",
    re.IGNORECASE,
)

_TITLE_SEASON_WORD_RE = re.compile(
    r"\bseason\s+(" + "|".join(_WORD_NUMBERS) + r")\b",
    re.IGNORECASE,
)


def _to_number(token):
    """A season token ("2", "02", "two") as an int, or None."""
    if token is None:
        return None
    token = str(token).strip().lower()
    if token.isdigit():
        return int(token)
    return _WORD_NUMBERS.get(token)


def parse_season_range(query):
    """Return (start, end) for a season range in query, or None.

    "Young Sheldon season 2 through 6" -> (2, 6)
    "Young Sheldon seasons two to six" -> (2, 6)
    "Young Sheldon season 6 through 2" -> (2, 6): the ends are
    put in order, so saying the range backwards still works.
    Anything without a range -> None.
    """
    if not query:
        return None
    m = _RANGE_RE.search(str(query))
    if not m:
        return None
    start = _to_number(m.group(1))
    end = _to_number(m.group(2))
    if start is None or end is None:
        return None
    if start == end:
        return None
    return (min(start, end), max(start, end))


def parse_single_season(query):
    """Return the single season number in query, or None.

    "Young Sheldon season 2" -> 2
    "Young Sheldon season two" -> 2
    A range is not a single season -> None, so a range is never
    mistaken for just its first season.
    """
    if not query:
        return None
    if parse_season_range(query) is not None:
        return None
    m = _SINGLE_RE.search(str(query))
    if not m:
        return None
    return _to_number(m.group(1))


def strip_season_clause(query):
    """Remove the season / season-range clause from a query.

    "Young Sheldon season 2 through 6" -> "Young Sheldon"
    "Young Sheldon season two" -> "Young Sheldon"
    "Young Sheldon" -> "Young Sheldon"
    This is what is sent to the AudioVault search: the site
    search is for the show itself, and the seasons are picked
    out of the results here, so a range in the spoken words
    never makes the site search come back empty.
    """
    if not query:
        return ""
    text = str(query)
    # "all seasons of Young Sheldon" / "every season of Young
    # Sheldon" is an all-seasons download of the show, not a
    # title — drop the prefix so the show name is what is
    # searched for and matched (bug 1, 2026-12-01).
    text = re.sub(
        r"^\s*(?:all|every)\s+(?:the\s+)?seasons?\s+(?:of\s+)?",
        " ", text, flags=re.IGNORECASE)
    text = _RANGE_RE.sub(" ", text)
    text = _SINGLE_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .,")
    return text.strip()


def season_number_of(title):
    """Return the season number in a result title, or None.

    "Young Sheldon - Season 02 (2018)" -> 2
    "Young Sheldon - Season 6" -> 6
    A title with no season in it -> None.
    """
    if not title:
        return None
    m = _TITLE_SEASON_RE.search(str(title))
    if m:
        return int(m.group(1))
    m = _TITLE_SEASON_WORD_RE.search(str(title))
    if m:
        return _to_number(m.group(1))
    return None


def filter_results_by_season(results, start, end):
    """Only the results whose season is between start and end.

    Results are returned in season order (2, 3, 4, 5, 6), not
    in the order AudioVault listed them. Results with no season
    number in their title are left out. This filters by season
    only — picking the right show is _exact_show_results' job
    in main.py, which runs first, so a season 2 of another show
    never reaches this helper in the real download path.
    """
    kept = []
    for result in results or []:
        name = result[1] if len(result) > 1 else ""
        season = season_number_of(name)
        if season is not None and start <= season <= end:
            kept.append((season, result))
    kept.sort(key=lambda item: item[0])
    return [result for _season, result in kept]
