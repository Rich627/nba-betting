#!/usr/bin/env python3
"""Read-only Kalshi history sync + reconciliation against Rich's hand ledger (2026-12-21).

Pulls fills (live + /historical/fills, de-duplicated by fill_id), settlements
(/portfolio/settlements) and archived settled positions (/historical/positions) since
--since, looks up every traded market (public /markets/{ticker}, falling back to
/historical/markets/{ticker}), keeps NBA markets only (KXNBA* series, plus multivariate
parlays with at least one KXNBA* leg; WNBA and everything else, e.g. the "Best AI" market,
go to excluded.csv), and writes to --out:

  fills.csv          one row per NBA fill (ET + MST time, ticker, side, count, price, fee)
  positions.csv      one row per NBA market: cost, fees, early-sale proceeds, settlement
                     payout, P&L, result
  daily_summary.csv  per MST date: positions, cost incl. fees, returned, P&L, won/lost
  excluded.csv       non-NBA markets that were skipped
  ledger_diff.md/csv comparison with rich-wallet.md (read-only; its 11/25-12/08 rows live
                     only in the NBA group's memory.md and are flagged, not parsed)

It never places, amends or cancels anything: only GET endpoints are used.

Cash accounting per market: a fill buys `outcome_side` at that side's price. Kalshi nets
YES against NO in one market, so a fill on the side opposite the open position closes it:
proceeds = closed x (1 - price paid) (= the YES price when selling YES). Payout comes from
the settlement record (revenue_dollars), else the archived position's realized P&L, else
the market result x remaining contracts. P&L = proceeds + payout - cost - fill fees.

  python3 -m kalshi.history --since 2026-11-01
  python3 -m kalshi.history --since 2026-11-01 --save-json raw.json   # keep the raw pull
  python3 -m kalshi.history --from-json raw.json                      # offline re-run
"""
import argparse
import csv
import datetime
import json
import os
import re
import sys
from collections import defaultdict
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from data import teams as T  # noqa: E402
from kalshi.client import KalshiClient, KalshiError, dec, load_credentials  # noqa: E402
from kalshi.config import Config  # noqa: E402

ET = ZoneInfo("America/New_York")
MST = ZoneInfo("America/Phoenix")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEDGER = os.path.expanduser("~/.whatsapp-channel/groups/120363428418779899@g.us/rich-wallet.md")
MEMORY_ONLY_DATES = ("2026-11-25", "2026-12-08")   # inclusive: ledger says these live in memory.md
ZH_TO_ABBR = {v: k for k, v in T.ZH.items()}
TOL = 0.25   # $ tolerance when comparing ledger amounts with the API


# ----------------------------------------------------------------------------- time
def parse_ts(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime.datetime.fromtimestamp(v, datetime.timezone.utc)
    s = str(v).replace("Z", "+00:00")
    if "." in s:   # trim sub-microsecond digits Kalshi sometimes sends
        head, tail = s.split(".", 1)
        frac = re.match(r"\d+", tail).group(0)
        s = f"{head}.{frac[:6]}{tail[len(frac):]}"
    dt = datetime.datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def fill_time(f):
    return parse_ts(f.get("created_time")) or parse_ts(f.get("ts"))


def fmt(dt, tz):
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else ""


def since_ts(date_str):
    d = datetime.date.fromisoformat(date_str)
    return int(datetime.datetime(d.year, d.month, d.day, tzinfo=MST).timestamp())


# ----------------------------------------------------------------------------- fetch
def fetch(client, since):
    """Raw pull (all GET). Returns a JSON-serialisable dict."""
    ts = since_ts(since)
    fills = {}
    for f in client.historical_fills(min_ts=ts) + client.fills(min_ts=ts):
        fills[f.get("fill_id") or f.get("trade_id")] = f      # live wins over archive copy
    settlements = client.settlements(min_ts=ts)
    try:
        hist_pos = client.historical_positions()
    except KalshiError as e:
        print(f" [history] /historical/positions unavailable: {e}")
        hist_pos = []
    tickers = sorted({f.get("ticker") or f.get("market_ticker") for f in fills.values()}
                     | {s["ticker"] for s in settlements})
    markets = {}
    for t in tickers:
        try:
            markets[t] = client.get_market_any(t)
        except KalshiError as e:
            print(f" [history] market {t}: {e}")
            markets[t] = {}
    return {"since": since, "fills": list(fills.values()), "settlements": settlements,
            "historical_positions": hist_pos, "markets": markets}


# ----------------------------------------------------------------------------- classify
def classify(ticker, market):
    """'game' | 'nba_other' | 'parlay' | None (not NBA)."""
    t = ticker or ""
    if t.startswith("KXNBAGAME-"):
        return "game"
    if t.startswith("KXNBA"):
        return "nba_other"
    legs = (market or {}).get("mve_selected_legs") or []
    if legs and any(str(l.get("event_ticker") or l.get("market_ticker") or "").startswith("KXNBA") for l in legs):
        return "parlay"
    return None


def team_of(ticker, market, kind):
    if kind == "game":
        return ticker.rsplit("-", 1)[-1]
    if kind == "parlay":
        return "PARLAY"
    sub = (market or {}).get("yes_sub_title") or ""
    for abbr, full in T.ABBR_TO_FULL.items():
        if full.split()[-1] in sub or abbr in ticker.rsplit("-", 1)[-1]:
            return abbr
    return ""


# ----------------------------------------------------------------------------- normalize
def normalize(raw):
    """-> (fill_rows, position_rows, excluded_rows)"""
    markets = raw.get("markets") or {}
    by_ticker = defaultdict(list)
    for f in raw.get("fills") or []:
        by_ticker[f.get("ticker") or f.get("market_ticker")].append(f)
    settle = {s["ticker"]: s for s in raw.get("settlements") or []}
    hpos = {p["ticker"]: p for p in raw.get("historical_positions") or [] if p.get("ticker")}
    fill_rows, positions, excluded = [], [], []
    for ticker in sorted(set(by_ticker) | set(settle)):
        m = markets.get(ticker) or {}
        kind = classify(ticker, m)
        fl = sorted(by_ticker.get(ticker, []), key=lambda f: fill_time(f) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc))
        if kind is None:
            excluded.append({"ticker": ticker, "title": m.get("title", ""), "fills": len(fl),
                             "first_fill_mst": fmt(fill_time(fl[0]), MST) if fl else ""})
            continue
        s = settle.get(ticker)
        netted = not (s and dec(s.get("yes_count_fp")) > 0 and dec(s.get("no_count_fp")) > 0) \
            and (hpos.get(ticker) or {}).get("netting_enabled", True) is not False
        q = dec(0)                      # signed net contracts, YES > 0
        cost = proceeds = fees = bought = dec(0)
        open_side = None
        for f in fl:
            c = dec(f.get("count_fp") or f.get("count"))
            side = f.get("outcome_side") or ("yes" if f.get("book_side") == "bid" else "no")
            yp = dec(f.get("yes_price_dollars"))
            price = yp if side == "yes" else (dec(f.get("no_price_dollars")) or 1 - yp)
            fee = dec(f.get("fee_cost"))
            fees += fee
            sign = 1 if side == "yes" else -1
            closed = min(c, abs(q)) if netted and q * sign < 0 else dec(0)
            proceeds += closed * (1 - price)
            opening = c - closed
            cost += opening * price
            bought += opening
            if opening > 0 and open_side is None:
                open_side = side
            q += sign * c if netted else 0
            t = fill_time(f)
            fill_rows.append({"time_et": fmt(t, ET), "time_mst": fmt(t, MST), "ticker": ticker,
                              "kind": kind, "team": team_of(ticker, m, kind), "outcome_side": side,
                              "action": "close" if closed else "open", "count": f"{c:f}",
                              "price": f"{price:.4f}", "fee": f"{fee:.4f}", "fill_id": f.get("fill_id", ""),
                              "order_id": f.get("order_id", "")})
        source = "settlement"
        payout = None
        if s:
            payout = dec(s.get("revenue_dollars")) if s.get("revenue_dollars") not in (None, "") \
                else dec(s.get("revenue") or 0) / 100
            if not fl:   # bought before --since: cost basis from the settlement record
                cost = dec(s.get("yes_total_cost_dollars")) + dec(s.get("no_total_cost_dollars"))
                bought = dec(s.get("yes_count_fp")) + dec(s.get("no_count_fp"))
                open_side = "yes" if dec(s.get("yes_count_fp")) > 0 else "no"
        elif ticker in hpos and hpos[ticker].get("realized_pnl_dollars") not in (None, ""):
            payout = dec(hpos[ticker]["realized_pnl_dollars"]) + cost - proceeds
            source = "historical_position"
        elif m.get("result") in ("yes", "no"):
            payout = (q if m["result"] == "yes" else -q) if q * (1 if m["result"] == "yes" else -1) > 0 else dec(0)
            source = "market_result"
        else:
            source = "open"
        first = fill_time(fl[0]) if fl else parse_ts((s or {}).get("settled_time"))
        settled_at = parse_ts((s or {}).get("settled_time"))
        pnl = (proceeds + payout - cost - fees) if payout is not None else None
        if payout is None:
            result = "open"
        elif payout > 0:
            result = "won"
        elif proceeds > 0:
            result = "sold"
        else:
            result = "lost"
        positions.append({
            "date_mst": fmt(first, MST)[:10], "date_et": fmt(first, ET)[:10],
            "first_fill_mst": fmt(first, MST)[11:], "ticker": ticker,
            "event_ticker": m.get("event_ticker") or ticker.rsplit("-", 1)[0], "kind": kind,
            "title": m.get("title", ""), "team": team_of(ticker, m, kind), "side": open_side or "",
            "contracts": f"{bought:.2f}", "avg_price": f"{(cost / bought):.4f}" if bought else "",
            "cost": f"{cost:.2f}", "fees": f"{fees:.2f}", "cost_incl_fees": f"{cost + fees:.2f}",
            "sale_proceeds": f"{proceeds:.2f}", "payout": "" if payout is None else f"{payout:.2f}",
            "pnl": "" if pnl is None else f"{pnl:.2f}", "result": result,
            "settled_mst": fmt(settled_at, MST), "source": source})
    positions.sort(key=lambda r: (r["date_mst"], r["first_fill_mst"], r["ticker"]))
    fill_rows.sort(key=lambda r: r["time_mst"])
    return fill_rows, positions, excluded


def daily_summary(positions):
    days = defaultdict(lambda: {"positions": 0, "cost_incl_fees": 0.0, "returned": 0.0, "pnl": 0.0,
                                "won": 0, "lost": 0, "sold": 0, "open": 0})
    for p in positions:
        d = days[p["date_mst"]]
        d["positions"] += 1
        d["cost_incl_fees"] += float(p["cost_incl_fees"])
        d["returned"] += float(p["sale_proceeds"]) + float(p["payout"] or 0)
        d["pnl"] += float(p["pnl"] or 0)
        d[p["result"]] += 1
    out, cum = [], 0.0
    for day in sorted(days):
        d = days[day]
        cum += d["pnl"]
        out.append({"date_mst": day, **{k: (round(v, 2) if isinstance(v, float) else v) for k, v in d.items()},
                    "cumulative_pnl": round(cum, 2)})
    return out


# ----------------------------------------------------------------------------- ledger
ROW = re.compile(r"^\|\s*(20\d\d-\d\d-\d\d)\s*\|(.*)$")
MONEY = re.compile(r"[−\-+]?\s*\$\s*([0-9]+(?:\.[0-9]+)?)")


def _money(cell):
    m = MONEY.search(cell or "")
    if not m:
        return None
    v = float(m.group(1))
    return -v if re.search(r"[−\-]\s*\$", cell) else v


def parse_ledger(text):
    """Table rows of rich-wallet.md -> dicts. Read-only."""
    rows = []
    for ln in text.splitlines():
        m = ROW.match(ln.strip())
        if not m:
            continue
        cells = [c.strip() for c in m.group(2).strip().strip("|").split("|")]
        if len(cells) < 5:
            continue
        market, pos, cost, payout, pnl = cells[:5]
        note = cells[5] if len(cells) > 5 else ""
        text_all = f"{market} {pos}"
        kind = "parlay" if "串關" in text_all else "spread" if "讓分" in text_all else "game"
        team = "PARLAY" if kind == "parlay" else ""
        if kind != "parlay":
            after = pos.split("·", 1)[-1]
            for zh, abbr in sorted(ZH_TO_ABBR.items(), key=lambda kv: -len(kv[0])):
                if zh in after:
                    team = abbr
                    break
        pending = any(w in payout for w in ("待", "—")) and _money(payout) is None
        rows.append({"date": m.group(1), "market": market, "position": pos, "kind": kind, "team": team,
                     "cost": _money(cost), "payout": None if pending else _money(payout),
                     "pnl": _money(pnl), "note": note})
    return rows


def _near(d1, d2, days=1):
    return abs((datetime.date.fromisoformat(d1) - datetime.date.fromisoformat(d2)).days) <= days


def diff_ledger(positions, ledger_rows):
    """Group both sides by (date, team, kind) and match within +/-1 day."""
    api = defaultdict(lambda: {"cost": 0.0, "returned": 0.0, "pnl": 0.0, "n": 0, "tickers": []})
    for p in positions:
        kind = "parlay" if p["kind"] == "parlay" else "game" if p["kind"] == "game" else "spread"
        g = api[(p["date_mst"], p["team"], kind)]
        g["cost"] += float(p["cost_incl_fees"])
        g["returned"] += float(p["sale_proceeds"]) + float(p["payout"] or 0)
        g["pnl"] += float(p["pnl"] or 0)
        g["n"] += 1
        g["tickers"].append(p["ticker"])
        g["open"] = g.get("open", False) or p["result"] == "open"
    led = defaultdict(lambda: {"cost": 0.0, "returned": 0.0, "n": 0, "pending": False})
    for r in ledger_rows:
        g = led[(r["date"], r["team"], r["kind"])]
        g["cost"] += r["cost"] or 0
        g["returned"] += r["payout"] or 0
        g["pending"] = g["pending"] or r["payout"] is None
        g["n"] += 1
    out, used = [], set()
    for key in sorted(led):
        d, team, kind = key
        cands = [k for k in api if k not in used and k[1] == team and k[2] == kind and _near(k[0], d)]
        cands.sort(key=lambda k: (k[0] != d, abs(api[k]["cost"] - led[key]["cost"])))
        L = led[key]
        if not cands:
            out.append({"status": "ledger_only", "ledger_date": d, "api_date": "", "team": team, "kind": kind,
                        "ledger_cost": round(L["cost"], 2), "api_cost": "", "ledger_returned": round(L["returned"], 2),
                        "api_returned": "", "api_pnl": "", "tickers": ""})
            continue
        k = cands[0]
        used.add(k)
        A = api[k]
        ok_cost = abs(A["cost"] - L["cost"]) <= TOL * max(1, L["n"])
        ok_ret = L["pending"] or A.get("open") or abs(A["returned"] - L["returned"]) <= TOL * max(1, L["n"])
        out.append({"status": "match" if ok_cost and ok_ret else "amount_mismatch", "ledger_date": d,
                    "api_date": k[0], "team": team, "kind": kind, "ledger_cost": round(L["cost"], 2),
                    "api_cost": round(A["cost"], 2), "ledger_returned": round(L["returned"], 2),
                    "api_returned": round(A["returned"], 2), "api_pnl": round(A["pnl"], 2),
                    "tickers": " ".join(A["tickers"])})
    for k in sorted(set(api) - used):
        A = api[k]
        mem = MEMORY_ONLY_DATES[0] <= k[0] <= MEMORY_ONLY_DATES[1]
        out.append({"status": "api_only_memory_md" if mem else "api_only", "ledger_date": "", "api_date": k[0],
                    "team": k[1], "kind": k[2], "ledger_cost": "", "api_cost": round(A["cost"], 2),
                    "ledger_returned": "", "api_returned": round(A["returned"], 2), "api_pnl": round(A["pnl"], 2),
                    "tickers": " ".join(A["tickers"])})
    out.sort(key=lambda r: (r["api_date"] or r["ledger_date"], r["team"]))
    return out


def diff_markdown(diff, daily, ledger_rows):
    led_days = defaultdict(lambda: [0, 0.0])
    for r in ledger_rows:
        led_days[r["date"]][0] += 1
        led_days[r["date"]][1] += r["cost"] or 0
    lines = ["# Kalshi API vs rich-wallet.md", "",
             f"Generated {datetime.datetime.now(MST):%Y-%m-%d %H:%M} MST. API dates are MST (first fill); "
             "the ledger date is the day Kai recorded it, so ±1 day is matched. "
             f"Ledger rows for {MEMORY_ONLY_DATES[0]}..{MEMORY_ONLY_DATES[1]} live in the group's memory.md "
             "and were not parsed (status api_only_memory_md).", "",
             "## Per day", "", "| MST date | API positions | API cost | API P&L | ledger rows | ledger cost | note |",
             "|---|---|---|---|---|---|---|"]
    for d in sorted({x["date_mst"] for x in daily} | set(led_days)):
        a = next((x for x in daily if x["date_mst"] == d), None)
        L = led_days.get(d)
        note = ""
        if a and not L:
            note = "memory.md only" if MEMORY_ONLY_DATES[0] <= d <= MEMORY_ONLY_DATES[1] else "**missing in ledger**"
        elif L and not a:
            note = "ledger only (record date may be ±1 day)"
        lines.append(f"| {d} | {a['positions'] if a else ''} | {a['cost_incl_fees']:.2f} | {a['pnl']:+.2f} | "
                     f"{L[0] if L else ''} | {L[1]:.2f} | {note} |" if a and L else
                     f"| {d} | {a['positions'] if a else ''} | {a['cost_incl_fees'] if a else ''} | "
                     f"{('%+.2f' % a['pnl']) if a else ''} | {L[0] if L else ''} | {('%.2f' % L[1]) if L else ''} | {note} |")
    counts = defaultdict(int)
    for r in diff:
        counts[r["status"]] += 1
    lines += ["", "## Row matching", "", ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())), "",
              "| status | ledger date | API date | team | kind | ledger cost | API cost | ledger returned | API returned | API P&L |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for r in diff:
        if r["status"] == "match":
            continue
        lines.append(f"| {r['status']} | {r['ledger_date']} | {r['api_date']} | {r['team']} | {r['kind']} | "
                     f"{r['ledger_cost']} | {r['api_cost']} | {r['ledger_returned']} | {r['api_returned']} | {r['api_pnl']} |")
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------- output
def write_csv(path, rows, fields=None):
    fields = fields or (list(rows[0].keys()) if rows else ["empty"])
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def run(raw, out_dir, ledger_path=LEDGER):
    os.makedirs(out_dir, exist_ok=True)
    fills, positions, excluded = normalize(raw)
    daily = daily_summary(positions)
    write_csv(os.path.join(out_dir, "fills.csv"), fills)
    write_csv(os.path.join(out_dir, "positions.csv"), positions)
    write_csv(os.path.join(out_dir, "daily_summary.csv"), daily)
    write_csv(os.path.join(out_dir, "excluded.csv"), excluded)
    ledger_rows = []
    if ledger_path and os.path.exists(ledger_path):
        with open(ledger_path, encoding="utf-8") as f:       # read-only
            ledger_rows = parse_ledger(f.read())
    diff = diff_ledger(positions, ledger_rows)
    write_csv(os.path.join(out_dir, "ledger_diff.csv"), diff)
    with open(os.path.join(out_dir, "ledger_diff.md"), "w", encoding="utf-8") as f:
        f.write(diff_markdown(diff, daily, ledger_rows))
    total = sum(float(p["pnl"] or 0) for p in positions)
    print(f"{len(positions)} NBA positions ({len(fills)} fills), {len(excluded)} non-NBA excluded, "
          f"P&L {total:+.2f}; ledger rows {len(ledger_rows)}; output {out_dir}")
    return {"fills": fills, "positions": positions, "daily": daily, "excluded": excluded, "diff": diff}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only Kalshi NBA history sync + ledger diff")
    ap.add_argument("--since", default="2026-11-01", help="MST date (default 2026-11-01)")
    ap.add_argument("--out", default=None, help="output dir (default data/kalshi_history/<today>)")
    ap.add_argument("--ledger", default=LEDGER)
    ap.add_argument("--from-json", help="re-run on a saved raw pull (no network)")
    ap.add_argument("--save-json", help="also save the raw API pull here")
    a = ap.parse_args(argv)
    out = a.out or os.path.join(ROOT, "data", "kalshi_history", datetime.datetime.now(MST).strftime("%Y%m%d"))
    if a.from_json:
        with open(a.from_json, encoding="utf-8") as f:
            raw = json.load(f)
    else:
        cfg = Config.from_env()
        key_id, pk = load_credentials()
        raw = fetch(KalshiClient(cfg.base_url, key_id=key_id, private_key=pk, allow_orders=False), a.since)
        if a.save_json:
            with open(a.save_json, "w", encoding="utf-8") as f:
                json.dump(raw, f)
    run(raw, out, a.ledger)
    return 0


if __name__ == "__main__":
    sys.exit(main())
