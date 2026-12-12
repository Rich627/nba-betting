#!/usr/bin/env python3
"""Starting lineups (projected + confirmed) from NBA.com's daily lineups JSON. FREE, no key.

Source: https://stats.nba.com/js/data/leaders/00_daily_lineups_YYYYMMDD.json — the static
file behind nba.com/players/todays-lineups. It is served by Akamai as a plain file, not by
the stats.nba.com API that times out from the mini (data/fetch_espn.py), and answered
in <1s on 2026-12-12. Verified that day for all 8 games:

  - "Expected"  lineupStatus: the league's projected starting five, 5 players per team,
                each with a position (PG/SG/SF/PF/C). On 2026-12-12 every evening game
                (7:00-10:00 pm ET) had one by 17:10 ET; when they first appear is not
                measured yet.
  - "Confirmed" lineupStatus: the official starting five (position set) PLUS the rest of
                the roster with an empty position, rosterStatus Active / Inactive. Posted
                about 30 minutes before tip, so a 1-3h pre-game sweep usually sees
                "Expected"; the pre-tip re-check (3-25 min before tip) sees "Confirmed".
  - A date with nothing posted yet answers 302 -> /error/ ("not posted", not an error).

Stored in starting_lineups, replaced per ET date on every fetch (latest state wins; older
dates stay for later backtests). game date + team abbreviation identify the game: NBA.com
abbreviations are the nba_api ones the games table uses.

GRACEFUL: fetch() raises on network trouble and the scheduler logs it and carries on; a
missing or empty feed simply leaves the lineup feature out of the prompt.

  python3 data/fetch_lineups.py                  # today's ET date
  python3 data/fetch_lineups.py --date 2026-12-12
"""
import argparse
import datetime
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data import teams as T  # noqa: E402
from data.injuries import norm_name  # noqa: E402

URL = "https://stats.nba.com/js/data/leaders/00_daily_lineups_{d}.json"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.nba.com/", "Accept": "application/json"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # a 302 here means "not posted yet"
        return None


def _get(url, timeout=15):
    """Payload dict, or None when the file is not posted (302 to the error page / 404)."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers=HEADERS), timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308, 403, 404):
            return None
        raise


def parse(payload):
    """NBA.com daily lineups JSON -> rows (one per listed player). Pure, unit-testable.
    starter = the player has a position slot (the starting five) and is Active."""
    rows = []
    for g in (payload or {}).get("games") or []:
        sides = {"home": g.get("homeTeam") or {}, "away": g.get("awayTeam") or {}}
        abbr = {s: (t.get("teamAbbreviation") or "").upper() for s, t in sides.items()}
        for side, t in sides.items():
            team, opp = abbr[side], abbr["away" if side == "home" else "home"]
            if not team:
                continue
            for p in t.get("players") or []:
                name = p.get("playerName") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x)
                if not name:
                    continue
                pos = (p.get("position") or "").strip()
                roster = (p.get("rosterStatus") or "").strip()
                rows.append({
                    "nba_game_id": str(g.get("gameId") or ""), "team": team, "opponent": opp,
                    "is_home": 1 if side == "home" else 0,
                    "player": name, "player_key": norm_name(name), "person_id": p.get("personId"),
                    "position": pos, "starter": 1 if pos and roster.lower() != "inactive" else 0,
                    "lineup_status": (p.get("lineupStatus") or "").strip(), "roster_status": roster,
                    "updated": p.get("timestamp"),
                })
    return rows


def store(con, et_date, rows, now=None):
    """Replace the date's rows. Nothing parsed -> keep whatever is stored. Returns rows written."""
    if not rows:
        return 0
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    con.execute("DELETE FROM starting_lineups WHERE game_date=?", (et_date,))
    con.executemany(
        "INSERT OR REPLACE INTO starting_lineups(game_date,team,player_key,player,person_id,nba_game_id,opponent,"
        "is_home,position,starter,lineup_status,roster_status,updated,as_of) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(et_date, r["team"], r["player_key"], r["player"], r["person_id"], r["nba_game_id"], r["opponent"],
          r["is_home"], r["position"], r["starter"], r["lineup_status"], r["roster_status"], r["updated"], stamp)
         for r in rows])
    con.commit()
    return len(rows)


def fetch(con, et_date, timeout=15):
    """Fetch + store one ET date ('YYYY-MM-DD'). Returns (rows, note)."""
    payload = _get(URL.format(d=et_date.replace("-", "")), timeout=timeout)
    if payload is None:
        return 0, "not posted"
    rows = parse(payload)
    n = store(con, et_date, rows)
    teams = {r["team"] for r in rows}
    confirmed = {r["team"] for r in rows if r["lineup_status"].lower() == "confirmed"}
    return n, f"{len(teams)} teams, {len(confirmed)} confirmed" if rows else "no lineups listed yet"


def upcoming_dates(con, hours_ahead=24, now=None):
    """ET dates of scheduled games tipping within `hours_ahead`."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    end = now + datetime.timedelta(hours=hours_ahead)
    return sorted({T.et_date(g["commence_time"]) for g in con.execute(
        "SELECT commence_time FROM games WHERE status='scheduled' AND commence_time IS NOT NULL")
        if now < T.parse_utc(g["commence_time"]) <= end})


def fetch_for_upcoming(con, hours_ahead=24, now=None):
    """Fetch every ET date with an upcoming game. Returns {date: note}."""
    return {d: "{} rows ({})".format(*fetch(con, d)) for d in upcoming_dates(con, hours_ahead, now)}


if __name__ == "__main__":
    from data.db import connect
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="ET date YYYY-MM-DD (default: today ET)")
    a = ap.parse_args()
    day = a.date or datetime.datetime.now(T.ET).date().isoformat()
    con = connect()
    print(day, fetch(con, day))
    for r in con.execute("SELECT team, lineup_status, GROUP_CONCAT(player, ', ') AS five FROM starting_lineups "
                         "WHERE game_date=? AND starter=1 GROUP BY team, lineup_status ORDER BY team", (day,)):
        print(f"  {r['team']} [{r['lineup_status']}] {r['five']}")
