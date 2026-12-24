#!/usr/bin/env python3
"""Kalshi moneyline auto-bet on the pre-game card (Rich approved 2026-12-21).

The card is the one the NBA group already gets: per game the consensus winner and its
probability P (rounded %), skipped when P <= 55 or fewer than 6 models agree on the winner
(rules unchanged, KALSHI_MIN_P / KALSHI_MIN_AGREE). For a card that is not skipped, the
best YES ask A (cents) of the winner's KXNBAGAME market picks the stake tier:

    A <= P-5        -> $20, limit price P-5
    P-5 < A <= P    -> $10, limit price P
    P < A <= P+5    -> $5,  limit price P+5
    A > P+5         -> no bet

(KALSHI_TIERS.) The order is a limit BUY YES at the tier's ceiling (never more than the
bracket allows), count = floor(stake / price), good-till-canceled with expiration_time =
scheduled tip-off, client_order_id derived from the game id. Moneyline only: no parlays,
no spreads, no in-game adds, at most one auto-bet per game (auto_bets primary key
(game_id, mode) + the client_order_id; a canceled bet is never replaced).

Order window (Rich approved 2026-12-24): an order is placed only when tip-off is 60..30 min
away (KALSHI_MAX/MIN_MINUTES_BEFORE_TIP), after the final injury reports. A card evaluated
earlier is stored as status 'deferred' (card fields kept on the row) and process_deferred()
evaluates it on a later scheduler run once the window opens; a card first seen inside the
last 30 min is skipped ('bet window passed'). Tiers, caps and card rules are unchanged.

When the pre-tip re-check re-runs the models (injury / lineup change), reconcile() cancels a
still-resting order if the card flipped to the other team, became a skip, could not be
re-run, or the new P puts the order's limit above its tier's new ceiling. Contracts that
already filled are kept (no selling).

Modes (KALSHI_MODE): off (default, nothing happens), dry_run (writes auto_bets rows and a
繁中 summary, never constructs an order-capable client), live (needs KALSHI_LIVE_CONFIRM=yes
and stored credentials, otherwise the row is 'blocked').

CLI:
  python3 -m kalshi.autobet check            # credentials + signed GET /portfolio/balance
  python3 -m kalshi.autobet status [--date YYYY-MM-DD]
"""
import argparse
import datetime
import os
import sys
from decimal import ROUND_HALF_UP, Decimal

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from data import teams as T  # noqa: E402
from kalshi.client import (CredentialsMissing, KalshiClient, KalshiError, OrdersDisabled,  # noqa: E402
                           dollars_to_cents, load_credentials)
from kalshi.config import Config  # noqa: E402

SERIES = "KXNBAGAME"
RETRYABLE = ("skipped", "blocked", "error", "deferred")   # no order exists; may be evaluated again
ACTIVE = ("dry_run", "placed", "submitting", "unknown")
PENDING_TASK = "nba-kalshi"
PENDING_PREFACE = ("NBA 系統 Kalshi 自動下單紀錄（kalshi/autobet.py）。這不是賽前卡，"
                   "不要改寫成買價卡格式；## 區塊原文照發到 NBA 群組。")
MON = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


# ----------------------------------------------------------------------------- card
def pct(x) -> int:
    return int((Decimal(str(x)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def card_from_consensus(game_id, home, away, consensus, tip_utc, cfg=None):
    """The card decision from engine.edge.weighted_consensus output (home perspective)."""
    cfg = cfg or Config.from_env()
    hp = float(consensus["home_win_prob"])
    team = home if hp >= 0.5 else away
    p = pct(hp if team == home else 1 - hp)
    n = int(consensus.get("n_models") or 0)
    agree_n = int(round(float(consensus.get("agreement") or 0) * n))
    skip = None
    if p <= cfg.min_p:
        skip = f"P {p}% <= {cfg.min_p}%"
    elif agree_n < cfg.min_agree:
        skip = f"models split {agree_n}/{n} (< {cfg.min_agree} agree)"
    return {"game_id": game_id, "home": home, "away": away, "team": team, "p": p,
            "agree_n": agree_n, "n_models": n, "tip_utc": tip_utc, "skip": skip}


def choose_tier(p: int, ask_cents: int, cfg: Config):
    """First bracket whose ceiling (P + offset, max 99) is >= the ask, or None."""
    for i, (off, stake) in enumerate(cfg.tiers, 1):
        ceiling = min(p + off, 99)
        if ceiling < 1:
            continue
        if ask_cents <= ceiling:
            count = int((Decimal(str(stake)) * 100) // ceiling)
            if count < 1:
                return None
            return {"tier": i, "stake": float(stake), "limit_cents": ceiling, "count": count,
                    "cost": round(count * ceiling / 100, 2)}
    return None


def max_ceiling(p, cfg):
    return min(p + max(off for off, _ in cfg.tiers), 99)


# ----------------------------------------------------------------------------- tickers
def _split_gid(game_id):
    d, match = game_id.split("_", 1)
    away, home = match.split("@")
    return d, away, home


def event_ticker(game_id):
    """'2026-12-21_PHI@PHX' -> 'KXNBAGAME-26DEC21PHIPHX' (ET date, away then home)."""
    d, away, home = _split_gid(game_id)
    y, m, dd = d.split("-")
    return f"{SERIES}-{y[2:]}{MON[int(m) - 1]}{dd}{away}{home}"


def market_ticker(game_id, team):
    return f"{event_ticker(game_id)}-{team}"


def client_order_id(game_id):
    """Allowed chars: letters, digits, _ - : + = / (max 64). One id per game."""
    d, away, home = _split_gid(game_id)
    return f"nba-auto-{d.replace('-', '')}-{away}-{home}"


def matchup(card):
    return T.matchup_zh(card["home"], card["away"])


# ----------------------------------------------------------------------------- db
COLS = ("game_id", "mode", "et_date", "team", "p", "agree_n", "n_models", "ask_cents", "tier",
        "stake_usd", "limit_cents", "count", "cost_usd", "ticker", "client_order_id", "order_id",
        "fill_count", "remaining_count", "status", "reason", "tip_utc", "created_at", "updated_at")


def get_row(con, game_id, mode):
    r = con.execute("SELECT * FROM auto_bets WHERE game_id=? AND mode=?", (game_id, mode)).fetchone()
    return dict(r) if r else None


def save_row(con, row):
    now = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    row = dict(row)
    row.setdefault("created_at", now)
    row["updated_at"] = now
    vals = [row.get(c) for c in COLS]
    con.execute(
        f"INSERT INTO auto_bets({','.join(COLS)}) VALUES({','.join('?' * len(COLS))}) "
        "ON CONFLICT(game_id, mode) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in COLS if c not in ("game_id", "mode", "created_at")),
        vals)
    con.commit()
    return row


def spent_today(con, et_date, mode):
    r = con.execute("SELECT COALESCE(SUM(cost_usd),0) FROM auto_bets WHERE et_date=? AND mode=? "
                    f"AND status IN ({','.join('?' * len(ACTIVE))})", (et_date, mode, *ACTIVE)).fetchone()
    return float(r[0] or 0)


# ----------------------------------------------------------------------------- clients
def public_client(cfg):
    """Read-only: no credentials, order endpoints refused."""
    return KalshiClient(cfg.base_url, allow_orders=False)


def trading_client(cfg):
    """Only for live mode with the explicit confirmation; raises CredentialsMissing."""
    if cfg.mode != "live" or not cfg.live_confirm:
        raise OrdersDisabled("live trading not confirmed")
    key_id, pk = load_credentials()
    return KalshiClient(cfg.base_url, key_id=key_id, private_key=pk, allow_orders=True)


# ----------------------------------------------------------------------------- evaluate
def _fmt_order(base, tier, ask):
    return (f"買 *{T.zh(base['team'])}*（模型 {base['p']}%）賣價 {ask} → ${tier['stake']:g} 檔，"
            f"限價 {tier['limit_cents']} × {tier['count']} 股 = ${tier['cost']:.2f}")


def evaluate(con, card, cfg, client=None, now=None, trader_factory=trading_client):
    """Evaluate one finalized card; place (live) or log (dry_run). Returns a 繁中 line or None."""
    now = now or utcnow()
    gid, mode = card["game_id"], cfg.mode
    existing = get_row(con, gid, mode)
    if existing and existing["status"] not in RETRYABLE:
        return None                                  # at most one auto-bet per game
    ticker = market_ticker(gid, card["team"])
    base = {"game_id": gid, "mode": mode, "et_date": gid[:10], "team": card["team"], "p": card["p"],
            "agree_n": card["agree_n"], "n_models": card["n_models"], "ticker": ticker,
            "client_order_id": client_order_id(gid), "tip_utc": card["tip_utc"],
            "created_at": (existing or {}).get("created_at")}
    base = {k: v for k, v in base.items() if v is not None}
    tag = "🧪 模擬" if mode == "dry_run" else "🤖"
    if card.get("skip"):
        save_row(con, {**base, "status": "skipped", "reason": f"card skip: {card['skip']}"})
        return None
    tip = T.parse_utc(card["tip_utc"])
    lead_s = (tip - now).total_seconds()
    if lead_s < cfg.min_lead_s:
        save_row(con, {**base, "status": "skipped", "reason": "too close to tip-off"})
        return None
    state, why = window_state(tip, now, cfg)
    if state == "early":
        save_row(con, {**base, "status": "deferred", "reason": why})
        return None                                  # a later run places it (process_deferred)
    if state == "passed":
        print(f" [kalshi] {gid}: skipped, {why}")
        save_row(con, {**base, "status": "skipped", "reason": why})
        return None
    trader = None
    if mode == "live":
        if not cfg.live_confirm:
            save_row(con, {**base, "status": "blocked", "reason": "KALSHI_LIVE_CONFIRM is not yes"})
            return f"⚠️ {matchup(card)}：live 模式但 KALSHI_LIVE_CONFIRM 不是 yes，沒下單"
        try:
            trader = trader_factory(cfg)
        except (CredentialsMissing, OrdersDisabled, ValueError) as e:
            save_row(con, {**base, "status": "blocked", "reason": f"credentials: {type(e).__name__}"})
            return f"⚠️ {matchup(card)}：找不到可用的 Kalshi 金鑰，沒下單"
    reader = trader or client or public_client(cfg)
    try:
        market = reader.get_market(ticker)
    except KalshiError as e:
        save_row(con, {**base, "status": "error", "reason": f"market lookup: {e}"[:300]})
        return f"⚠️ {matchup(card)}：找不到 Kalshi 市場 {ticker}（{e.status}），沒下單"
    if market.get("status") not in (None, "active"):
        save_row(con, {**base, "status": "skipped", "reason": f"market status {market.get('status')}"})
        return None
    ask = dollars_to_cents(market.get("yes_ask_dollars"))
    if not ask or ask <= 0 or ask >= 100:
        save_row(con, {**base, "status": "skipped", "reason": "no YES ask"})
        return f"⏭ {matchup(card)} {T.zh(card['team'])}：目前沒有賣單，不買"
    base["ask_cents"] = ask
    tier = choose_tier(card["p"], ask, cfg)
    if not tier:
        save_row(con, {**base, "status": "skipped", "reason": f"ask {ask} > ceiling {max_ceiling(card['p'], cfg)}"})
        return f"⏭ {matchup(card)} {T.zh(card['team'])}：賣價 {ask} > 上限 {max_ceiling(card['p'], cfg)}，不買"
    base.update({"tier": tier["tier"], "stake_usd": tier["stake"], "limit_cents": tier["limit_cents"],
                 "count": tier["count"], "cost_usd": tier["cost"]})
    if cfg.daily_cap_usd is not None and spent_today(con, gid[:10], mode) + tier["cost"] > cfg.daily_cap_usd + 1e-9:
        save_row(con, {**base, "status": "skipped", "reason": f"daily cap ${cfg.daily_cap_usd:g}"})
        return f"⏭ {matchup(card)} {T.zh(card['team'])}：已到每日上限 ${cfg.daily_cap_usd:g}，不買"
    if mode == "dry_run":
        save_row(con, {**base, "status": "dry_run", "reason": None})
        return f"{tag}｜{matchup(card)} " + _fmt_order(base, tier, ask) + "，開賽自動失效"
    return _place_live(con, base, card, tier, ask, trader, tip)


def window_state(tip, now, cfg):
    """('early' | 'open' | 'passed', reason). Open = tip-MAX <= now <= tip-MIN (inclusive)."""
    lo, hi = cfg.min_minutes_before_tip, cfg.max_minutes_before_tip
    lead_min = (tip - now).total_seconds() / 60
    opens = (tip - datetime.timedelta(minutes=hi)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if lead_min > hi:
        return "early", f"deferred: bet window opens {opens} ({hi}-{lo} min before tip-off)"
    if lead_min < lo:
        return "passed", f"bet window passed: {lead_min:.0f} min before tip-off (window {hi}-{lo} min)"
    return "open", ""


def _transient(e):
    return isinstance(e, KalshiError) and (e.status == 408 or e.status >= 500)


def _place_live(con, base, card, tier, ask, trader, tip):
    row = save_row(con, {**base, "status": "submitting", "reason": None})   # crash-safe marker
    coid = base["client_order_id"]
    try:
        found = trader.find_order(base["ticker"], coid)
    except Exception:  # noqa: BLE001 — lookup is best effort; the DB row already guards repeats
        found = None
    if found:
        save_row(con, {**row, "status": "placed", "order_id": found.get("order_id"),
                       "reason": "existing order with this client_order_id"})
        return None
    try:
        res = trader.create_order(base["ticker"], tier["limit_cents"], tier["count"], coid,
                                  int(tip.timestamp()))
    except KalshiError as e:
        if e.status == 409:
            o = None
            try:
                o = trader.find_order(base["ticker"], coid)
            except Exception:  # noqa: BLE001
                pass
            save_row(con, {**row, "status": "placed" if o else "unknown",
                           "order_id": (o or {}).get("order_id"), "reason": f"409 {e.code}"})
            return None if o else f"⚠️ {matchup(card)}：Kalshi 回 409（{e.code}），請到 Kalshi 確認，不會重送"
        if _transient(e):
            save_row(con, {**row, "status": "unknown", "reason": str(e)[:300]})
            return f"⚠️ {matchup(card)}：下單結果不明（HTTP {e.status}），請到 Kalshi 確認，系統不會重送"
        save_row(con, {**row, "status": "error", "reason": str(e)[:300]})
        return f"⚠️ {matchup(card)}：Kalshi 拒絕下單（{e.status} {e.code}）"
    except Exception as e:  # noqa: BLE001 — network timeout etc.: the order may exist
        save_row(con, {**row, "status": "unknown", "reason": f"{type(e).__name__}: {str(e)[:200]}"})
        return f"⚠️ {matchup(card)}：下單結果不明（{type(e).__name__}），請到 Kalshi 確認，系統不會重送"
    filled = float(res.get("fill_count") or 0)
    remaining = float(res.get("remaining_count") or 0)
    save_row(con, {**row, "status": "placed", "order_id": res.get("order_id"),
                   "fill_count": filled, "remaining_count": remaining})
    fill_note = f"，已成交 {filled:g} 股" if filled else "，掛單中"
    return f"🤖 已下單｜{matchup(card)} " + _fmt_order(base, tier, ask) + fill_note + "，開賽自動失效"


# ----------------------------------------------------------------------------- recheck
def _still_valid(row, card, cfg):
    if card is None:
        return False, "重跑失敗或模型未啟用，卡片撤回"
    if card.get("skip"):
        return False, f"卡片改跳過（{card['skip']}）"
    if card["team"] != row["team"]:
        return False, f"勝方翻成 {T.zh(card['team'])}"
    off = cfg.tiers[(row.get("tier") or 1) - 1][0]
    ceiling = min(card["p"] + off, 99)
    if row.get("limit_cents") and row["limit_cents"] > ceiling:
        return False, f"模型降到 {card['p']}%，限價 {row['limit_cents']} 超過新上限 {ceiling}"
    return True, ""


def reconcile(con, game_id, card, cfg, client=None, now=None, trader_factory=trading_client):
    """After a pre-tip re-run. `card` None = the card was withdrawn (re-run failed / no models).
    Places a first bet if none exists yet; otherwise cancels a resting order that no longer
    matches the card. Never places a second bet for the same game."""
    row = get_row(con, game_id, cfg.mode)
    if not row or row["status"] in RETRYABLE:
        if card:
            return evaluate(con, card, cfg, client, now, trader_factory)
        if row and row["status"] == "deferred":   # withdrawn card must not be bet later
            save_row(con, {**row, "status": "skipped", "reason": "card withdrawn before bet window"})
        return None
    if row["status"] not in ACTIVE:
        return None
    keep, why = _still_valid(row, card, cfg)
    if keep:
        return None
    label = T.matchup_zh(*reversed(_split_gid(game_id)[1:]))
    if cfg.mode == "dry_run":
        save_row(con, {**row, "status": "canceled", "reason": f"dry_run would cancel: {why}"})
        return f"🧪 模擬取消｜{label} {T.zh(row['team'])}：{why}"
    try:
        trader = trader_factory(cfg)
    except (CredentialsMissing, OrdersDisabled, ValueError) as e:
        save_row(con, {**row, "reason": f"cancel blocked ({type(e).__name__}): {why}"})
        return f"⚠️ {label}：{why}，但無法取消掛單（金鑰/確認未設），請手動到 Kalshi 取消"
    order_id = row.get("order_id")
    try:
        if not order_id:
            o = trader.find_order(row["ticker"], row["client_order_id"])
            order_id = (o or {}).get("order_id")
        if not order_id:
            save_row(con, {**row, "status": "canceled", "reason": f"no order found to cancel: {why}"})
            return f"🛑 {label} {T.zh(row['team'])}：{why}（Kalshi 上沒有這張單）"
        res = trader.cancel_order(order_id, row["ticker"])
        reduced = float(res.get("reduced_by") or 0)
    except KalshiError as e:
        if e.status == 404:
            save_row(con, {**row, "status": "canceled", "order_id": order_id,
                           "reason": f"cancel 404 (already filled/expired/canceled): {why}"})
            return f"🛑 {label} {T.zh(row['team'])}：{why}；掛單已不在（可能已成交），請確認"
        save_row(con, {**row, "reason": f"cancel failed {e.status}: {why}"[:300]})
        return f"⚠️ {label}：{why}，取消失敗（{e.status}），請手動到 Kalshi 取消"
    except Exception as e:  # noqa: BLE001
        save_row(con, {**row, "reason": f"cancel failed {type(e).__name__}: {why}"[:300]})
        return f"⚠️ {label}：{why}，取消失敗（{type(e).__name__}），請手動到 Kalshi 取消"
    save_row(con, {**row, "status": "canceled", "order_id": order_id, "remaining_count": 0,
                   "reason": f"canceled {reduced:g} resting: {why}"})
    return f"🛑 已取消掛單｜{label} {T.zh(row['team'])}：{why}（撤回 {reduced:g} 股，已成交的保留）"


# ----------------------------------------------------------------------------- entry points
def process(con, cards, cfg=None, recheck=False, client=None, now=None, trader_factory=trading_client):
    """cards: [(game_id, card or None)]. Returns 繁中 lines. Never raises per game."""
    cfg = cfg or Config.from_env()
    if cfg.mode == "off":
        return []
    lines = []
    for gid, card in cards:
        try:
            line = (reconcile(con, gid, card, cfg, client, now, trader_factory) if recheck
                    else evaluate(con, card, cfg, client, now, trader_factory) if card else None)
        except Exception as e:  # noqa: BLE001
            print(f" [kalshi] {gid} FAILED: {type(e).__name__}: {str(e)[:200]}")
            line = None
        if line:
            lines.append(line)
    return lines


def deferred_card(con, row):
    """Rebuild the card stored on a 'deferred' row, with the game's CURRENT tip-off time.
    Returns (card, None) or (None, reason) when the game is no longer scheduled."""
    g = con.execute("SELECT status, commence_time FROM games WHERE game_id=?", (row["game_id"],)).fetchone()
    if not g or g["status"] != "scheduled" or not g["commence_time"]:
        return None, f"game no longer scheduled ({g['status'] if g else 'missing'})"
    _, away, home = _split_gid(row["game_id"])
    return {"game_id": row["game_id"], "home": home, "away": away, "team": row["team"], "p": row["p"],
            "agree_n": row["agree_n"], "n_models": row["n_models"], "tip_utc": g["commence_time"],
            "skip": None}, None


def process_deferred(con, cfg=None, client=None, now=None, trader_factory=trading_client):
    """Evaluate every 'deferred' card whose order window is open (or has passed, which logs a
    skip). Run on every scheduler pass after the regular evaluation. Returns 繁中 lines."""
    cfg = cfg or Config.from_env()
    if cfg.mode == "off":
        return []
    now = now or utcnow()
    lines = []
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM auto_bets WHERE mode=? AND status='deferred' ORDER BY tip_utc", (cfg.mode,))]
    for row in rows:
        gid = row["game_id"]
        try:
            card, why = deferred_card(con, row)
            if card is None:
                save_row(con, {**row, "status": "skipped", "reason": why})
                continue
            if window_state(T.parse_utc(card["tip_utc"]), now, cfg)[0] == "early":
                if card["tip_utc"] != row.get("tip_utc"):   # tip-off moved: keep the row current
                    save_row(con, {**row, "tip_utc": card["tip_utc"],
                                   "reason": window_state(T.parse_utc(card["tip_utc"]), now, cfg)[1]})
                continue
            line = evaluate(con, card, cfg, client, now, trader_factory)
        except Exception as e:  # noqa: BLE001
            print(f" [kalshi] deferred {gid} FAILED: {type(e).__name__}: {str(e)[:200]}")
            line = None
        if line:
            lines.append(line)
    return lines


def summary(lines, cfg):
    head = "🤖 *Kalshi 自動下單*" + ("（模擬，未送單）" if cfg.mode == "dry_run" else "")
    return head + "\n" + "\n".join(lines)


# ----------------------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="verify stored credentials with a signed balance read")
    st = sub.add_parser("status", help="print auto_bets rows")
    st.add_argument("--date", help="ET game date YYYY-MM-DD (default: all)")
    a = ap.parse_args(argv)
    cfg = Config.from_env()
    if a.cmd == "check":
        try:
            key_id, pk = load_credentials()
        except CredentialsMissing as e:
            print(f"FAIL: {e}")
            return 1
        from kalshi.client import key_type
        c = KalshiClient(cfg.base_url, key_id=key_id, private_key=pk)
        bal = c.get_balance()
        print(f"OK: {key_type(pk)} key, {cfg.base_url}, balance ${bal.get('balance_dollars') or bal.get('balance', 0) / 100}")
        print(f"mode={cfg.mode} live_confirm={'yes' if cfg.live_confirm else 'no'} tiers={cfg.tiers} cap={cfg.daily_cap_usd}")
        return 0
    from data.db import connect
    con = connect()
    q, args = "SELECT * FROM auto_bets", ()
    if a.date:
        q, args = q + " WHERE et_date=?", (a.date,)
    for r in con.execute(q + " ORDER BY tip_utc", args):
        print(" | ".join(f"{k}={r[k]}" for k in ("game_id", "mode", "team", "p", "ask_cents", "tier",
                                                    "limit_cents", "count", "status", "reason")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
