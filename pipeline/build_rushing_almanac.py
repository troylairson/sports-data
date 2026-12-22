"""Build the data for the football almanac's rushing leaders table.

For each NFL season from FIRST_SEASON to LAST_SEASON this script finds the top
three players by regular-season rushing yards (plus anyone tied for third) and
records their rushing line and the team(s) they played for, under the name the
team used that year.

Everything comes from NFL.com, the league's official statistics:

  * the season rushing leaderboard: yards, attempts, touchdowns, long, 20+ yard
    runs, first downs and fumbles
  * each leader's career page: team and games played

nflverse, used elsewhere on this site, starts in 1999 and its totals are derived
from play-by-play, so some differ from the official ones by a few yards.

Usage:
    python pipeline/build_rushing_almanac.py [--first 1990] [--last 2025]
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "pipeline" / ".cache"
OUT = ROOT / "site" / "src" / "data" / "rushing-leaders.json"
NFL = "https://www.nfl.com"

FIRST_SEASON = 1990
LAST_SEASON = 2025
TOP = 3

# NFL.com may file a season under the franchise's current name.
# current name -> (first season, last season, name) where it differed.
FORMER_NAMES = {
    "Arizona Cardinals": [(1988, 1993, "Phoenix Cardinals")],
    "Los Angeles Rams": [(1995, 2015, "St. Louis Rams")],
    "Los Angeles Chargers": [(1961, 2016, "San Diego Chargers")],
    "Las Vegas Raiders": [(1982, 1994, "Los Angeles Raiders"), (1995, 2019, "Oakland Raiders")],
    "Tennessee Titans": [(1960, 1996, "Houston Oilers"), (1997, 1998, "Tennessee Oilers")],
    "Washington Commanders": [(1937, 2019, "Washington Redskins"), (2020, 2021, "Washington Football Team")],
}

# NFL.com's career page for these players has no tables.
# (season, slug) -> (team, games), from nflverse player stats.
MISSING_CAREER = {
    (2017, "kareem-hunt"): ("Kansas City Chiefs", 16),
    (2019, "nick-chubb"): ("Cleveland Browns", 16),
    (2021, "nick-chubb"): ("Cleveland Browns", 14),
    (2022, "nick-chubb"): ("Cleveland Browns", 17),
}


def team_in(team: str, season: int) -> str:
    for lo, hi, name in FORMER_NAMES.get(team, []):
        if lo <= season <= hi:
            return name
    return team


def fetch(name: str, url: str) -> str:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / name
    if not path.exists():
        print(f"  downloading {name}", file=sys.stderr)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; sports-data)"})
        with urllib.request.urlopen(req, timeout=60) as res:
            path.write_bytes(res.read())
    return path.read_text(encoding="utf-8")


def tables(page: str) -> list[list[dict]]:
    """Every HTML table on the page, as rows keyed by column heading."""
    out = []
    for table in re.findall(r"<table.*?</table>", page, re.S):
        rows = []
        for tr in re.findall(r"<tr\b.*?</tr>", table, re.S):
            cells = re.findall(r"<t[dh]\b.*?</t[dh]>", tr, re.S)
            rows.append([" ".join(html.unescape(re.sub(r"<[^>]+>", " ", c)).split()) for c in cells])
            slug = re.search(r'href="/players/([^/"]+)/', tr)
            rows[-1].append(slug.group(1) if slug else "")
        head = rows[0][:-1] + ["slug"]
        out.append([dict(zip(head, r)) for r in rows[1:]])
    return out


def season_leaders(season: int) -> list[dict]:
    page = fetch(
        f"nfl_rushing_{season}.html",
        f"{NFL}/stats/player-stats/category/rushing/{season}/reg/all/rushingyards/desc",
    )
    board = tables(page)[0]
    assert len(board) > TOP, f"unexpected leaderboard for {season}"
    cutoff = sorted((int(r["Rush Yds"]) for r in board), reverse=True)[TOP - 1]
    return [r for r in board if int(r["Rush Yds"]) >= cutoff]


def career_rows(slug: str) -> list[dict]:
    """The player's season-by-season rushing table."""
    page = fetch(f"nfl_player_{slug}.html", f"{NFL}/players/{slug}/stats/career")
    # Receiving has a YDS column too; only the rushing table has both ATT and FUM.
    return next((t for t in tables(page) if t and {"ATT", "YDS", "FUM"} <= t[0].keys()), [])


def build(first: int, last: int) -> dict:
    years = range(first, last + 1)
    with ThreadPoolExecutor(4) as pool:
        boards = dict(zip(years, pool.map(season_leaders, years)))
        slugs = sorted({r["slug"] for board in boards.values() for r in board})
        careers = dict(zip(slugs, pool.map(career_rows, slugs)))

    seasons = []
    for season, board in boards.items():
        leaders = []
        for r in board:
            yds, att = int(r["Rush Yds"]), int(r["Att"])
            stints = [c for c in careers[r["slug"]] if c["YEAR"] == str(season)]
            if (season, r["slug"]) in MISSING_CAREER:
                team, games = MISSING_CAREER[season, r["slug"]]
                stints = [{"TEAM": team, "G": games, "YDS": yds}]
            # Guards against a slug that points at a different player.
            assert sum(int(c["YDS"] or 0) for c in stints) == yds, (season, r["Player"], stints)
            # NFL.com prints 0 where a stat is missing: nobody carries 200 times
            # without a first down, and those rows have no fumble count either.
            tracked = int(r["Rush 1st"]) > 0
            leaders.append({
                "rank": 1 + sum(int(o["Rush Yds"]) > yds for o in board),
                "player": r["Player"],
                "teams": [team_in(c["TEAM"], season) for c in reversed(stints)],
                "g": sum(int(c["G"]) for c in stints),
                "att": att,
                "yds": yds,
                "td": int(r["TD"]),
                "long": int(r["Lng"]),
                "r20": int(r["20+"]),
                "fd": int(r["Rush 1st"]) if tracked else None,
                "fum": int(r["Rush FUM"]) if tracked else None,
            })
        seasons.append({"season": season, "leaders": leaders})
    return {
        "meta": {
            "seasons": [first, last],
            "generated": date.today().isoformat(),
            "source": "NFL.com",
        },
        "seasons": seasons,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--first", type=int, default=FIRST_SEASON)
    ap.add_argument("--last", type=int, default=LAST_SEASON)
    args = ap.parse_args()

    data = build(args.first, args.last)
    OUT.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
