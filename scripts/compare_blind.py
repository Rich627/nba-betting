#!/usr/bin/env python3
"""Blind-vs-live report for the 2026-12-06 experiment (read-only).

Question: do the 7 models add anything beyond the market once they cannot see it?
On 2026-12-06 the live consensus (prompt includes the market line) correlated 0.967 with
the de-vigged market and had Brier .2129 vs the market's .2118 — i.e. it mostly echoed
the market. The blind variant (scripts/run_scheduler.py, blind_predictions table) gets
the same prompt minus every piece of market information.

Prints, over settled non-tied games that have BOTH a live and a blind prediction:
  n, Brier of live consensus / blind consensus / market (vig-free, prediction-time),
  correlation of each consensus with the market, and the paired blind-minus-market
  Brier difference with a 95% CI (normal approximation).
Consensus = equal-weight mean of the models' home win probabilities.

  python3 scripts/compare_blind.py            # uses NBA_DB or ./nba.db
  python3 scripts/compare_blind.py --db /path/to/copy.db
"""
import argparse
import math
import os
import sqlite3
import sys
from statistics import mean

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from data.db import DB_PATH  # noqa: E402
from engine.edge import market_home_prob  # noqa: E402


def _corr(x, y):
    if len(x) < 3:
        return float("nan")
    mx, my = mean(x), mean(y)
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    return sxy / math.sqrt(sxx * syy) if sxx > 0 and syy > 0 else float("nan")


def _brier(ps, ys):
    return mean((p - y) ** 2 for p, y in zip(ps, ys)) if ps else float("nan")


def _diff_ci(a, b, ys):
    d = [(p - y) ** 2 - (q - y) ** 2 for p, q, y in zip(a, b, ys)]
    if len(d) < 2:
        return float("nan"), (float("nan"), float("nan"))
    m = mean(d)
    se = math.sqrt(sum((x - m) ** 2 for x in d) / (len(d) - 1) / len(d))
    return m, (m - 1.96 * se, m + 1.96 * se)


def _fallback_market(con, gid):
    """Vig-free home probability from the stored odds when the blind row has none."""
    try:
        from data.fetch_odds import game_odds_dict
        return market_home_prob(game_odds_dict(con, gid))
    except Exception:  # noqa: BLE001
        return None


def collect(con):
    """[(game_id, live_hp, blind_hp, market_hp, home_won)] for settled games with both."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='blind_predictions'").fetchone():
        return []
    blind = {}
    for r in con.execute(
        "SELECT game_id, win_prob, market_home_prob, home_won FROM blind_predictions "
        "WHERE market='moneyline' AND settled_at IS NOT NULL AND home_won IS NOT NULL AND win_prob IS NOT NULL"
    ):
        b = blind.setdefault(r["game_id"], {"p": [], "m": [], "y": r["home_won"]})
        b["p"].append(r["win_prob"])
        if r["market_home_prob"] is not None:
            b["m"].append(r["market_home_prob"])
    live = {}
    for r in con.execute(
        "SELECT game_id, win_prob FROM predictions WHERE market='moneyline' AND win_prob IS NOT NULL"
    ):
        live.setdefault(r["game_id"], []).append(r["win_prob"])
    out = []
    for gid, b in sorted(blind.items()):
        if gid not in live:
            continue
        mk = mean(b["m"]) if b["m"] else _fallback_market(con, gid)
        if mk is None:
            continue
        out.append((gid, mean(live[gid]), mean(b["p"]), mk, int(b["y"])))
    return out


def report(rows):
    if not rows:
        return "no settled games with both a live and a blind prediction yet"
    _, lv, bl, mk, ys = zip(*rows)
    d, (lo, hi) = _diff_ci(bl, mk, ys)
    dl, (llo, lhi) = _diff_ci(lv, mk, ys)
    return "\n".join([
        f"settled games with both variants: n={len(rows)}  ({rows[0][0][:10]} .. {rows[-1][0][:10]})",
        f"Brier  live consensus  {_brier(lv, ys):.4f}",
        f"Brier  blind consensus {_brier(bl, ys):.4f}",
        f"Brier  market (vig-free, prediction time) {_brier(mk, ys):.4f}",
        f"corr(blind consensus, market) {_corr(bl, mk):.3f}   corr(live consensus, market) {_corr(lv, mk):.3f}",
        f"Brier blind - market {d:+.4f}  95% CI [{lo:+.4f}, {hi:+.4f}]",
        f"Brier live  - market {dl:+.4f}  95% CI [{llo:+.4f}, {lhi:+.4f}]",
        "(negative = better than the market; a CI that includes 0 = no demonstrated difference)",
    ])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB_PATH, help="SQLite path (default: NBA_DB or ./nba.db); opened read-only")
    a = ap.parse_args()
    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    print(report(collect(con)))


if __name__ == "__main__":
    main()
