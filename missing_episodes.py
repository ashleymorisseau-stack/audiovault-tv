"""Missing episodes and missing seasons for Audio Vault TV.

Ashley, 2026-12-14: "have Samantha look for the shows, all the
episodes that are missing, and put them into each season folder,
and for each show that is missing, put the episodes in there."

How it works:
- The episodes she has are read from her channel (main.py hands
  them in as (season, file path) pairs).
- TVmaze (a free TV listings site, no key needed) says how many
  episodes each season really has. Its season numbers do not
  always match AudioVault's (Doctor Who 2024 is a separate show
  there, American Dad's season 10 has 3 episodes there), so
  TVmaze is only a hint for the report: a season is "maybe
  missing episodes" when TVmaze lists more than she has.
- AudioVault says which seasons can be downloaded. A season on
  AudioVault that she does not have is a missing season.
- To fill a season with gaps, the whole AudioVault season is
  downloaded to a staging folder (AudioVault only offers whole
  seasons), and files_to_add() picks only the episodes she does
  not already have. main.py moves those into her season folder
  and deletes the rest of the staging folder.

Pure functions, except tvmaze_season_counts(), which does the web
lookup through a get_json function that can be swapped in tests.
"""

import re
from collections import defaultdict

try:
    from season_range import season_number_of
except ImportError:  # season_range.py ships with main.py
    season_number_of = None

TVMAZE = "https://api.tvmaze.com"

_SXE_RE = re.compile(r"[Ss](\d{1,2})\s*[.\-_ ]?\s*[Ee](\d{1,3})")
_NXN_RE = re.compile(r"(?<!\d)(\d{1,2})x(\d{2,3})(?!\d)")
_YEAR_RE = re.compile(r"\((\d{4})")


def episode_key(filename):
    """(season, episode) from a file name, or None.

    "Young Sheldon - S02 E01 A High-Pitched Buzz.mp3" -> (2, 1)
    "[S10.E01] Roger Passes the Bar.mp3" -> (10, 1)
    "Friends 3x05.mp3" -> (3, 5)
    "01 Ruby Reborn.mp3" -> None (no season in the name)
    """
    text = str(filename or "")
    m = _SXE_RE.search(text) or _NXN_RE.search(text)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def title_key(filename):
    """File name boiled down for comparing two copies of one
    episode: lower case, no extension, letters and digits only.
    "[S14.E02] The Devil's Chord.mp3" and "[S14.E02] The Devils
    Chord.mp3" give the same key."""
    name = str(filename or "")
    name = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", name)
    return re.sub(r"[^a-z0-9]", "", name.lower())


def owned_by_season(entries):
    """What she has, per season.

    entries: (season, file path) pairs; season may be None.
    Returns {season: {"count": n, "episodes": {ep numbers},
    "titles": {title keys}, "folders": {folder: n files}}}.
    Files with no season are left out.
    """
    owned = {}
    for season, path in entries or []:
        if season is None:
            continue
        info = owned.setdefault(season, {
            "count": 0, "episodes": set(), "titles": set(),
            "folders": defaultdict(int)})
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
        folder = str(path)[:len(str(path)) - len(name)].rstrip("\\/")
        info["count"] += 1
        key = episode_key(name)
        if key is not None and key[0] == season:
            info["episodes"].add(key[1])
        info["titles"].add(title_key(name))
        info["folders"][folder] += 1
    return owned


def main_folder_of(info):
    """The folder holding most of a season's files, or None."""
    folders = (info or {}).get("folders") or {}
    if not folders:
        return None
    return max(folders.items(), key=lambda kv: kv[1])[0]


def files_to_add(staged_names, season, info):
    """Which downloaded files she does not have yet.

    staged_names: file names from the downloaded season.
    info: owned_by_season()[season], or None if she has none.
    A file is added when its episode number is not one she has.
    When episode numbers cannot be read (on her copy or on the
    download), the boiled-down title is compared instead, so
    two copies of one episode are never both kept.
    """
    if not info:
        return list(staged_names or [])
    have_eps = info.get("episodes") or set()
    have_titles = info.get("titles") or set()
    keep = []
    for name in staged_names or []:
        key = episode_key(name)
        if key is not None and have_eps:
            if key[1] not in have_eps:
                keep.append(name)
            continue
        if title_key(name) not in have_titles:
            keep.append(name)
    return keep


def season_results(results):
    """AudioVault results grouped by season: {season: [results]}.

    AudioVault often lists a season twice, a regular version and
    a "New Description" version. The regular one is used, and the
    New Description one only when there is no regular one. Seasons
    split into parts ("Season 01 Part 1", "Part 2") keep every
    part. Results with no season number are left out.
    """
    groups = defaultdict(lambda: {"regular": [], "new": []})
    for result in results or []:
        name = result[1] if len(result) > 1 else ""
        season = season_number_of(name) if season_number_of else None
        if season is None:
            m = re.search(r"[Ss]eason\s*0*(\d{1,2})", name or "")
            season = int(m.group(1)) if m else None
        if season is None:
            continue
        kind = "new" if "new description" in (name or "").lower() else "regular"
        groups[season][kind].append(result)
    return {s: (g["regular"] or g["new"]) for s, g in sorted(groups.items())}


def year_hint(names):
    """Earliest "(1963)" style year in folder or file names, or None.
    Picks Doctor Who (1963) over Doctor Who (2005) on TVmaze."""
    years = [int(m.group(1)) for n in names or []
             for m in [_YEAR_RE.search(str(n))] if m]
    years = [y for y in years if 1930 <= y <= 2100]
    return min(years) if years else None


def _plain(text):
    text = re.sub(r"^\s*classic\s+", "", str(text or "").lower())
    return re.sub(r"[^a-z0-9]", "", text)


def tvmaze_season_counts(show_name, year=None, get_json=None):
    """{season: episode count} from TVmaze, or None if not found.

    get_json(url, params) -> parsed JSON; defaults to requests.
    Only a show whose name matches exactly is used. When a year is
    given, the show that premiered that year wins. Specials are not
    counted.
    """
    if get_json is None:
        import requests

        def get_json(url, params=None):
            r = requests.get(url, params=params, timeout=20)
            r.raise_for_status()
            return r.json()
    query = re.sub(r"^\s*classic\s+", "", str(show_name or ""),
                   flags=re.IGNORECASE).strip()
    if not query:
        return None
    hits = get_json(f"{TVMAZE}/search/shows", {"q": query}) or []
    wanted = _plain(show_name)
    exact = [h["show"] for h in hits
             if _plain(h.get("show", {}).get("name")) == wanted]
    if not exact:
        return None
    show = exact[0]
    if year is not None:
        for s in exact:
            if str(s.get("premiered") or "")[:4] == str(year):
                show = s
                break
    episodes = get_json(f"{TVMAZE}/shows/{show['id']}/episodes", None) or []
    counts = defaultdict(int)
    for ep in episodes:
        if ep.get("season") is not None and ep.get("number") is not None:
            counts[int(ep["season"])] += 1
    return dict(sorted(counts.items())) or None


def build_plan(owned, av_seasons, expected=None):
    """What is missing for one show.

    owned: owned_by_season() result.
    av_seasons: season_results() of the show on AudioVault.
    expected: tvmaze_season_counts() result, or None.
    Returns {"missing_seasons": [n...], "gap_seasons":
    [(season, have, expected)...]} — gap seasons are only listed
    when AudioVault has that season, since nothing else can fill
    them.
    """
    expected = expected or {}
    missing = [s for s in av_seasons if s not in owned]
    gaps = []
    for season, info in sorted(owned.items()):
        want = expected.get(season)
        if season in av_seasons and want and info["count"] < want:
            gaps.append((season, info["count"], want))
    return {"missing_seasons": missing, "gap_seasons": gaps}


def _season_list(seasons):
    seasons = sorted(seasons)
    if len(seasons) == 1:
        return f"season {seasons[0]}"
    return ("seasons " + ", ".join(str(s) for s in seasons[:-1])
            + f" and {seasons[-1]}")


def describe_plan(show, plan):
    """Plain spoken summary of a plan."""
    parts = []
    if plan["missing_seasons"]:
        parts.append(f"you are missing {_season_list(plan['missing_seasons'])}")
    for season, have, want in plan["gap_seasons"]:
        diff = want - have
        parts.append(f"season {season} may be missing {diff} "
                     f"episode{'s' if diff != 1 else ''}")
    if not parts:
        return f"I didn't find anything missing from {show}."
    return f"For {show}, " + ", ".join(parts) + "."
