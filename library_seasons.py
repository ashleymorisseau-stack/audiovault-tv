"""Library check for Audio Vault TV: which seasons of a show
Ashley already has, so a voice download only fetches the ones
she is missing.

Ashley, 2026-12-01 (bug 1): when she asks Samantha to download
a show, it should download ALL seasons, and it should know what
seasons she already has and download only the missing ones.
The old _vault_already_downloaded only looked inside the folder
of the download batch that was running right then — it never
looked at her channels or her Downloads folders. This module is
the pure part of the new check: given names of folders and files
she already has, which season numbers do they cover, and how do
you take a list of search results down to one entry per season,
dropping the ones she already has.

Pure functions only, no wx, no network, no file walking here —
main.py does the walking and hands in the names. That keeps this
easy to test headlessly.
"""

import re

try:
    from season_range import season_number_of
except ImportError:  # season_range.py ships with main.py; keep a fallback
    season_number_of = None


def _season_from_name(name):
    """Season number hidden in a folder or file name, or None.

    "Young Sheldon - Season 02 (2018)" -> 2
    "Young Sheldon - S02E01.mp3" -> 2
    "Season 6" -> 6
    "young sheldon season 6" -> 6
    """
    text = (name or "").strip()
    if not text:
        return None
    if season_number_of is not None:
        found = season_number_of(text)
        if found is not None:
            return found
    sm = re.search(r"[Ss](\d{1,2})[Ee]\d", text)
    if sm:
        return int(sm.group(1))
    sm = re.search(r"[Ss]eason\s*0*(\d{1,2})", text)
    if sm:
        return int(sm.group(1))
    return None


def seasons_from_names(names):
    """The set of season numbers covered by a list of folder/file
    names. Names with no season in them add nothing.

    seasons_from_names(["Young Sheldon - Season 02 (2018)",
                        "Young Sheldon - S03E01.mp3",
                        "Young Sheldon - Season 02 (2018)"])
        -> {2, 3}
    """
    found = set()
    for name in names or []:
        season = _season_from_name(name)
        if season is not None:
            found.add(season)
    return found


def dedupe_results_by_season(results):
    """One result per season, in season order, keeping the first
    result for each season.

    AudioVault can list the same season twice — for example
    "Young Sheldon - Season 7 (2024)" and a "New Description"
    version of the same season. Without this, an all-seasons
    download would fetch season 7 twice. Results with no season
    number are kept as they are, in their original order.
    """
    if not results:
        return []
    by_season = {}
    order = []
    for result in results:
        name = result[1] if len(result) > 1 else ""
        season = _season_from_name(name)
        if season is None:
            order.append(result)
            continue
        if season not in by_season:
            by_season[season] = result
    # Season-numbered results in season order, then any
    # season-less results after them, in their original order.
    return [by_season[s] for s in sorted(by_season)] + order


def split_missing(results, owned_seasons):
    """Split search results into (missing, already_have).

    missing: one result per season she does not already have.
    already_have: sorted season numbers she already has, among
    the seasons in the results. A result with no season number
    is always treated as missing — there is nothing to match it
    against.
    """
    deduped = dedupe_results_by_season(results)
    owned = set(owned_seasons or [])
    missing = []
    already = []
    for result in deduped:
        name = result[1] if len(result) > 1 else ""
        season = _season_from_name(name)
        if season is not None and season in owned:
            already.append(season)
        else:
            missing.append(result)
    return missing, sorted(set(already))


def format_season_list(seasons):
    """Plain spoken season list: [1, 2, 3] -> "seasons 1, 2 and 3";
    [4] -> "season 4". Empty list -> ""."""
    seasons = sorted(set(seasons or []))
    if not seasons:
        return ""
    if len(seasons) == 1:
        return f"season {seasons[0]}"
    return "seasons " + ", ".join(str(s) for s in seasons[:-1]) + \
        f" and {seasons[-1]}"
