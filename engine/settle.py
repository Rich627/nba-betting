#!/usr/bin/env python3
"""Settlement + model track-record.

2026-11-05 rewrite. The previous version graded every moneyline pick at a hardcoded
flat 1.91. Models overwhelmingly pick favourites priced 1.3-1.7, so that inflated every
wallet — the MLB sibling's "GLM +2821" was this artifact, and re-scored at real prices
all seven MLB models lost. Here every pick is graded at the price the picked side
actually carried: predictions.odds (median across books, captured when the prediction
was made), falling back to the current stored median if that is missing. A pick with
no price at all stays UNGRADED and never enters the wallet.

  settle(con)                          grade predictions -> predictions.result/pnl,
                                       rebuild model_record, snapshot model_wallet_history
  grade_recommendations_for_game(con)  grade engine.edge recs (moneyline/spread/total)
  weights_from_record(con)             consensus weights: uniform unless a model's Brier is
                                       significantly better/worse (paired, >=100 games)
  settle_blind(con)                    record outcomes for the blind (no-market) experiment
"""
import argparse
import datetime
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data.db import connect  # noqa: E402
from data.fetch_odds import game_odds_dict  # noqa: E402

STAKE = 100.0


def _final_games(con):
    return {r["game_id"]: r for r in con.execute(
        "SELECT game_id, home_team, away_team, home_score, away_score, commence_time FROM games "
        "WHERE status='final' AND home_score IS NOT NULL AND away_score IS NOT NULL"
    )}


def settle(con, stake=STAKE):
    """Grade every ungraded moneyline prediction on a final game at its real price,
    then rebuild model_record from the predictions table. Returns
    {model: [bets, wins, pnl]} for every model with at least one graded pick."""
    finals = _final_games(con)
    rows = con.execute(
        "SELECT rowid, game_id, model, pick, odds FROM predictions "
        "WHERE market='moneyline' AND settled_at IS NULL"
    ).fetchall()
    odds_cache = {}
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for p in rows:
        g = finals.get(p["game_id"])
        if not g:
            continue
        hs, as_ = g["home_score"], g["away_score"]
        price = p["odds"]
        if hs == as_:
            result, pnl = "PUSH", 0.0
        else:
            winner = g["home_team"] if hs > as_ else g["away_team"]
            if not price or price <= 1:
                if p["game_id"] not in odds_cache:
                    odds_cache[p["game_id"]] = game_odds_dict(con, p["game_id"])
                o = odds_cache[p["game_id"]]
                # Fallback only to a PRE-GAME snapshot; an in-play price is not a bet we could have made.
                pre_game = bool(o) and (not g["commence_time"] or (o.get("fetched_at") or "") < g["commence_time"])
                price = (o.get("ml_home") if p["pick"] == g["home_team"] else o.get("ml_away")) if pre_game else None
            if not price or price <= 1:
                result, pnl = "UNGRADED", None
            elif p["pick"] == winner:
                result, pnl = "WON", round(stake * (price - 1), 2)
            else:
                result, pnl = "LOST", -stake
        con.execute(
            "UPDATE predictions SET result=?, pnl=?, odds=COALESCE(odds, ?), settled_at=? WHERE rowid=?",
            (result, pnl, price if result in ("WON", "LOST") else None, now, p["rowid"]),
        )
    # Rebuild the wallet from graded picks (idempotent; UNGRADED/PUSH excluded from bets).
    rec = {}
    for r in con.execute(
        "SELECT model, COUNT(*) AS bets, SUM(result='WON') AS wins, SUM(pnl) AS pnl "
        "FROM predictions WHERE market='moneyline' AND result IN ('WON','LOST') GROUP BY model"
    ):
        rec[r["model"]] = [r["bets"], r["wins"], round(r["pnl"] or 0.0, 1)]
        con.execute(
            """INSERT INTO model_record(model,bets,wins,pnl,updated_at) VALUES(?,?,?,?,datetime('now'))
               ON CONFLICT(model) DO UPDATE SET bets=excluded.bets,wins=excluded.wins,pnl=excluded.pnl,
               updated_at=datetime('now')""",
            (r["model"], r["bets"], r["wins"], round(r["pnl"] or 0.0, 1)),
        )
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    for m, (b, w, pnl) in rec.items():
        con.execute(
            "INSERT OR REPLACE INTO model_wallet_history(as_of_date,model,bets,wins,pnl) VALUES(?,?,?,?,?)",
            (today, m, b, w, pnl),
        )
    con.commit()
    return rec


def grade_recommendations_for_game(con, game_id, stake=STAKE):
    """Grade every stored recommendation for one FINAL game and persist result/pnl.
    Returns [{market, pick, odds, result, pnl}]."""
    g = con.execute(
        "SELECT status, home_team, away_team, home_score, away_score FROM games WHERE game_id=?", (game_id,)
    ).fetchone()
    if not g or g["status"] != "final" or g["home_score"] is None or g["away_score"] is None:
        return []
    hs, as_ = g["home_score"], g["away_score"]
    margin, total = hs - as_, hs + as_
    actual_winner = "home" if hs > as_ else "away"
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    recs = con.execute(
        "SELECT id, market, pick, odds, line FROM recommendations WHERE game_id=?", (game_id,)
    ).fetchall()
    for r in recs:
        market, pick, odds, line = r["market"], r["pick"], r["odds"], r["line"]
        result = "UNGRADED"
        if market == "moneyline":
            result = "PUSH" if hs == as_ else ("WON" if pick == actual_winner else "LOST")
        elif market == "spread" and line is not None:
            side = pick.split(" ")[0]
            side_margin = margin if side == "home" else -margin
            v = side_margin + line
            result = "PUSH" if v == 0 else ("WON" if v > 0 else "LOST")
        elif market == "total" and line is not None:
            if total == line:
                result = "PUSH"
            else:
                result = "WON" if ((pick == "over") == (total > line)) else "LOST"
        if result in ("WON", "LOST") and (not odds or odds <= 1):
            result = "UNGRADED"
        if result == "WON":
            pnl = round(stake * (odds - 1), 2)
        elif result == "LOST":
            pnl = -stake
        elif result == "PUSH":
            pnl = 0.0
        else:
            pnl = None
        con.execute(
            "UPDATE recommendations SET result=?, pnl=?, settled_at=? WHERE id=?",
            (result, pnl, now, r["id"]),
        )
        out.append({"market": market, "pick": pick, "odds": odds, "line": line, "result": result, "pnl": pnl})
    con.commit()
    return out


# Weighting (2026-12-06, replaces the hit-rate/PnL z-gate). The old gate compared each
# model's hit rate with 50%; models that mostly pick favourites clear that trivially, so
# the gate was always open and weights followed wallet P&L noise (Claude 2.19 ... GLM
# 0.004 on 2026-12-06 while the Brier scores were statistically tied). Now every model
# weighs 1.0 unless its PROBABILITY quality differs significantly from the others':
WEIGHT_MIN_GAMES = 100     # settled games every model predicted
WEIGHT_Z = 1.96            # two-sided 95% on the paired Brier difference
WEIGHT_SLOPE = 0.1         # weight change per unit of t-statistic (beyond the gate)
WEIGHT_CAP = (0.5, 1.5)


def brier_differences(con):
    """{model: [B_model(g) - mean_j B_j(g)]} over settled, non-tied games that EVERY
    model with a live moneyline prediction on those games predicted. Pairing on the same
    games removes game difficulty; the cross-model mean is the reference (comparing with
    the consensus instead would penalise every model by Jensen's inequality)."""
    rows = con.execute(
        "SELECT p.game_id, p.model, p.win_prob, g.home_score > g.away_score AS home_won "
        "FROM predictions p JOIN games g ON g.game_id = p.game_id "
        "WHERE p.market='moneyline' AND p.win_prob IS NOT NULL AND g.status='final' "
        "AND g.home_score IS NOT NULL AND g.away_score IS NOT NULL AND g.home_score != g.away_score"
    ).fetchall()
    by_game = {}
    for r in rows:
        by_game.setdefault(r["game_id"], {})[r["model"]] = (r["win_prob"] - r["home_won"]) ** 2
    if not by_game:
        return {}
    models = sorted({m for g in by_game.values() for m in g})
    common = [g for g in by_game.values() if all(m in g for m in models)]
    out = {m: [] for m in models}
    for g in common:
        mean_b = sum(g.values()) / len(g)
        for m in models:
            out[m].append(g[m] - mean_b)
    return out


def weights_from_record(con, min_games=WEIGHT_MIN_GAMES, z=WEIGHT_Z, slope=WEIGHT_SLOPE, cap=WEIGHT_CAP):
    """Consensus weights. {} (= uniform) unless at least one model's per-game Brier is
    significantly different from the cross-model mean on >= min_games common settled
    games (paired t, 95% CI excluding 0). Then a significant model gets
    1 - slope * t (t < 0 = better Brier = more weight), capped to `cap`; every other
    model stays at 1.0. Wallet P&L and hit rate no longer play any part."""
    diffs = brier_differences(con)
    if not diffs or len(diffs) < 2:
        return {}
    n = len(next(iter(diffs.values())))
    if n < min_games:
        return {}
    weights, any_sig = {}, False
    for m, d in diffs.items():
        mean_d = sum(d) / n
        var = sum((x - mean_d) ** 2 for x in d) / (n - 1)
        se = math.sqrt(var / n)
        t = mean_d / se if se > 0 else 0.0
        if abs(t) >= z:
            any_sig = True
            weights[m] = round(min(max(1.0 - slope * t, cap[0]), cap[1]), 3)
        else:
            weights[m] = 1.0
    return weights if any_sig else {}


def settle_blind(con):
    """Record outcomes for the blind experiment (blind_predictions). No prices, no
    wallets: the experiment is judged on Brier only (scripts/compare_blind.py).
    Returns the number of rows newly settled. Never touches the live tables."""
    has = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='blind_predictions'").fetchone()
    if not has:
        return 0
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = con.execute(
        "UPDATE blind_predictions SET settled_at=?, home_won=("
        "  SELECT CASE WHEN g.home_score > g.away_score THEN 1 WHEN g.home_score < g.away_score THEN 0 END"
        "  FROM games g WHERE g.game_id = blind_predictions.game_id) "
        "WHERE settled_at IS NULL AND game_id IN (SELECT game_id FROM games WHERE status='final' "
        "AND home_score IS NOT NULL AND away_score IS NOT NULL)",
        (now,),
    )
    con.commit()
    return cur.rowcount


def leaderboard(con):
    """[(model, bets, wins, pnl)] sorted by pnl desc."""
    return [tuple(r) for r in con.execute(
        "SELECT model,bets,wins,pnl FROM model_record WHERE bets>0 ORDER BY pnl DESC"
    )]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--stake", type=float, default=STAKE)
    a = ap.parse_args()
    con = connect()
    rec = settle(con, stake=a.stake)
    if rec:
        print("model wallet (graded at real median prices):")
        for m, (b, w, pnl) in sorted(rec.items(), key=lambda x: -x[1][2]):
            print(f"  {m:10} {w}/{b} wins  pnl {pnl:+.0f}")
        print("weights:", weights_from_record(con) or "uniform (no model's Brier differs significantly)")
    else:
        print("nothing graded yet — need final games with stored moneyline predictions + prices")
