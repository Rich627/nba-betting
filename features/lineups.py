#!/usr/bin/env python3
"""Lineup features — tonight's starting five (NBA.com, data/fetch_lineups.py) against the
team's usual starters.

Per team:
  status        "confirmed" (official, ~30 min before tip) or "expected" (projected)
  starters      tonight's five
  missing       usual starters (started >= 60% of the team's last 10 games) not in the five
  new           tonight's starters who started < 30% of those games
  inactive      Confirmed-Inactive players who play >= 15 min a night (ESPN season minutes),
                other than the missing usual starters (those are flagged inactive in place)
  strength      minutes-weighted same-position strength (features.zscore composite, last-10
                form) of tonight's five, of the usual five, and the difference

Usual starts come from player_game_stats (ESPN box scores, `started`), strictly before
the game's date. Players are matched by data.injuries.norm_name, so NBA.com and ESPN
spellings ("Jokić" / "Jokic", "Jr" / "Jr.") line up. Every part degrades on its own:
no box scores -> no usual/strength comparison, the five and the status are still shown.

  python3 features/lineups.py <game_id>
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data.injuries import minutes_lookup, norm_name  # noqa: E402

WINDOW = 10           # team games that define "usual"
USUAL_SHARE = 0.6     # started >= 60% of them -> usual starter
NEW_SHARE = 0.3       # started < 30% of them -> new starter
MIN_GAMES = 3         # fewer team games -> no usual/strength comparison
ROTATION_MIN = 15.0   # an inactive player matters from this many minutes a night
MIN_MATCHED = 4       # strength needs at least 4 of a five matched to box-score history


def tonight(con, team, game_date):
    """The stored NBA.com lineup for a team on an ET date, or None."""
    rows = con.execute(
        "SELECT player, player_key, starter, lineup_status, roster_status, updated FROM starting_lineups "
        "WHERE game_date=? AND team=? ORDER BY starter DESC, rowid", (game_date, team)).fetchall()
    starters = [r for r in rows if r["starter"]]
    if not starters:
        return None
    confirmed = any((r["lineup_status"] or "").lower() == "confirmed" for r in starters)
    return {"status": "confirmed" if confirmed else "expected",
            "starters": [r["player"] for r in starters],
            "inactive": [r["player"] for r in rows if (r["roster_status"] or "").lower() == "inactive"],
            "updated": max((r["updated"] or "") for r in rows) or None}


def usual_starters(con, team, before_date, window=WINDOW):
    """(team games used, {player_key: {name, starts, min}}) over the team's last `window`
    games strictly before `before_date`."""
    gids = [r["game_id"] for r in con.execute(
        "SELECT game_id, MAX(game_date) d FROM player_game_stats WHERE team=? AND game_date<? "
        "GROUP BY game_id ORDER BY d DESC LIMIT ?", (team, before_date, window))]
    if not gids:
        return 0, {}
    marks = ",".join("?" * len(gids))
    rows = con.execute(
        f"SELECT pl.name, SUM(COALESCE(p.started,0)) starts, AVG(p.min) mins FROM player_game_stats p "
        f"JOIN players pl ON pl.player_id=p.player_id WHERE p.team=? AND p.game_id IN ({marks}) "
        f"GROUP BY p.player_id", (team, *gids)).fetchall()
    out = {}
    for r in rows:
        key = norm_name(r["name"])
        if key and (key not in out or r["starts"] > out[key]["starts"]):
            out[key] = {"name": r["name"], "starts": int(r["starts"] or 0), "min": float(r["mins"] or 0.0)}
    return len(gids), out


def strength_table(con, before_date, window=WINDOW):
    """{player_key: (strength, rolling minutes)} from last-`window` form before the date.
    Empty when there are no box scores (or pandas is unavailable)."""
    from features.rolling import load_player_games, rolling_form
    from features.zscore import player_strength, position_zscores
    df = load_player_games(con, before_date=before_date)
    if df.empty:
        return {}
    zdf = position_zscores(rolling_form(df, window=window))
    st = player_strength(zdf)
    out = {}
    for _, r in zdf.iterrows():
        try:
            mins = float(r.get("r_min") or 0.0)
        except (TypeError, ValueError):
            mins = 0.0
        out[norm_name(r["name"])] = (st.get(int(r["player_id"]), 0.0), mins if mins == mins else 0.0)
    return out


def five_strength(names, table):
    """Minutes-weighted strength of a five, or None when fewer than MIN_MATCHED are known."""
    hits = [table[norm_name(n)] for n in names if norm_name(n) in table]
    if len(hits) < MIN_MATCHED:
        return None
    den = sum(max(m, 1.0) for _, m in hits)
    return sum(s * max(m, 1.0) for s, m in hits) / den


def team_features(con, team, game_date, table=None):
    lu = tonight(con, team, game_date)
    if not lu:
        return None
    five = {norm_name(n) for n in lu["starters"]}
    n_games, usual = usual_starters(con, team, game_date)
    feat = dict(lu, games=n_games, missing=[], new=[], strength=None, strength_usual=None)
    if n_games >= MIN_GAMES:
        feat["missing"] = sorted(
            ({"player": u["name"], "starts": u["starts"], "min": round(u["min"], 1)}
             for k, u in usual.items() if u["starts"] >= USUAL_SHARE * n_games and k not in five),
            key=lambda x: (-x["starts"], -x["min"]))
        feat["new"] = [{"player": n, "starts": usual.get(norm_name(n), {}).get("starts", 0)}
                       for n in lu["starters"] if usual.get(norm_name(n), {}).get("starts", 0) < NEW_SHARE * n_games]
        if table:
            usual_five = [u["name"] for u in sorted(usual.values(), key=lambda u: (-u["starts"], -u["min"]))[:5]]
            s_now, s_usual = five_strength(lu["starters"], table), five_strength(usual_five, table)
            if s_now is not None and s_usual is not None:
                feat["strength"], feat["strength_usual"] = round(s_now, 3), round(s_usual, 3)
    out = {norm_name(n) for n in lu["inactive"]}
    for m in feat["missing"]:
        m["inactive"] = norm_name(m["player"]) in out
    listed = {norm_name(m["player"]) for m in feat["missing"]}
    mins, _ = minutes_lookup(con, team)
    feat["inactive"] = sorted(
        ({"player": n, "min": round(mins.get(norm_name(n), 0.0), 1)} for n in lu["inactive"]
         if mins.get(norm_name(n), 0.0) >= ROTATION_MIN and norm_name(n) not in listed), key=lambda x: -x["min"])
    return feat


def game_lineups(con, game_id):
    """{"date", "teams": {team: features}} for a game, or None when neither team's lineup
    is posted. Look-ahead safe: usual starts and strength use games before the date."""
    from data import teams as T
    g = con.execute("SELECT home_team, away_team, game_date, commence_time FROM games WHERE game_id=?",
                    (game_id,)).fetchone()
    if not g:
        return None
    day = T.et_date(g["commence_time"]) if g["commence_time"] else g["game_date"]
    if not con.execute("SELECT 1 FROM starting_lineups WHERE game_date=? AND team IN (?,?) AND starter=1 LIMIT 1",
                       (day, g["home_team"], g["away_team"])).fetchone():
        return None
    try:
        table = strength_table(con, day)
    except Exception as e:  # noqa: BLE001
        print(f"   [lineups] strength unavailable for {game_id}: {type(e).__name__}: {str(e)[:100]}")
        table = {}
    teams = {t: team_features(con, t, day, table) for t in (g["home_team"], g["away_team"])}
    return {"date": day, "teams": teams}


def safe_game_lineups(con, game_id):
    """game_lineups() that never raises: a failure means no lineup line, as before 2026-12-12."""
    try:
        return game_lineups(con, game_id)
    except Exception as e:  # noqa: BLE001
        print(f"   [lineups] WARNING {game_id}: {type(e).__name__}: {str(e)[:120]} (prompt without lineups)")
        return None


def diff(base, current):
    """Starting-lineup changes that matter for the pre-tip re-check (pure, conservative).

    `base` is the lineups dict the models saw (stored on the 'predict' snapshot, see
    game_lineups); `current` is {team: tonight(...)} for the same date. Per team:
      - "five":     the current lineup is CONFIRMED with a full five whose set of players
                    differs from the five the models saw (projected -> confirmed with the
                    same five is not a change; a still-projected five never triggers);
      - "inactive": a starter the models saw is now listed Inactive.
    A team missing on either side (not posted / no data) is skipped, never a change.
    Returns [{team, kind, out, in}] — `out` the seen starters no longer starting (or now
    inactive), `in` the new starters (empty for "inactive")."""
    changes = []
    for team, seen in ((base or {}).get("teams") or {}).items():
        now = (current or {}).get(team)
        if not seen or not now or not seen.get("starters"):
            continue
        seen_names = {norm_name(n): n for n in seen["starters"]}
        now_names = {norm_name(n): n for n in now.get("starters") or []}
        inactive = {norm_name(n) for n in now.get("inactive") or []}
        if (now.get("status") == "confirmed" and len(now_names) >= 5
                and set(now_names) != set(seen_names)):
            changes.append({"team": team, "kind": "five",
                            "out": [seen_names[k] for k in seen_names if k not in now_names],
                            "in": [now_names[k] for k in now_names if k not in seen_names]})
        elif inactive & set(seen_names):
            changes.append({"team": team, "kind": "inactive",
                            "out": [seen_names[k] for k in seen_names if k in inactive], "in": []})
    return changes


def changes_since(con, game_id, base):
    """diff() of the stored baseline lineups against what is in starting_lineups now.
    Never raises: no baseline, no current data or any failure -> [] (no re-run)."""
    try:
        if not base or not base.get("teams"):
            return []
        day = base.get("date")
        if not day:
            return []
        return diff(base, {t: tonight(con, t, day) for t in base["teams"]})
    except Exception as e:  # noqa: BLE001
        print(f"   [lineups] WARNING {game_id}: lineup re-check skipped: {type(e).__name__}: {str(e)[:120]}")
        return []


def prompt_line(lu, team):
    """Compact per-team line for the LLM prompt."""
    f = (lu or {}).get("teams", {}).get(team)
    if not f:
        return "not posted"
    head = "confirmed" if f["status"] == "confirmed" else "projected, not yet confirmed"
    parts = [f"{head}: {', '.join(f['starters'])}"]
    if f["missing"]:
        parts.append("usual starters not starting: " + ", ".join(
            f"{m['player']} ({m['starts']}/{f['games']} starts, {m['min']:.0f} mpg"
            + (", inactive)" if m.get("inactive") else ")") for m in f["missing"][:4]))
    if f["new"]:
        parts.append("new starters: " + ", ".join(
            f"{n['player']} ({n['starts']}/{f['games']} starts)" for n in f["new"][:4]))
    if f["inactive"]:
        parts.append("other inactive: " + ", ".join(f"{i['player']} ({i['min']:.0f} mpg)" for i in f["inactive"][:5]))
    if f["strength"] is not None:
        parts.append(f"starting-five strength {f['strength']:+.2f} vs usual five {f['strength_usual']:+.2f} "
                     f"({f['strength'] - f['strength_usual']:+.2f})")
    return "; ".join(parts)


def prompt_text(lu, home, away):
    """The prompt value, or None when nothing is posted (the prompt then has no lineup line)."""
    if not lu or not any(lu.get("teams", {}).values()):
        return None
    return f"{home}: {prompt_line(lu, home)} | {away}: {prompt_line(lu, away)}"


if __name__ == "__main__":
    from data.db import connect
    con = connect()
    gid = sys.argv[1]
    lu = game_lineups(con, gid)
    g = con.execute("SELECT home_team, away_team FROM games WHERE game_id=?", (gid,)).fetchone()
    print(prompt_text(lu, g["home_team"], g["away_team"]) if g else f"game {gid} not found")
