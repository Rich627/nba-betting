import os
import tempfile
import unittest

from kalshi import history as H
from tests.kalshi_fakes import FakeSession
from kalshi.client import KalshiClient


def fill(fid, ticker, side, count, yes_price, t, fee="0.0100"):
    yp = float(yes_price)
    return {"fill_id": fid, "trade_id": fid, "order_id": "o" + fid, "ticker": ticker, "market_ticker": ticker,
            "outcome_side": side, "book_side": "bid" if side == "yes" else "ask", "count_fp": f"{count}.00",
            "yes_price_dollars": f"{yp:.4f}", "no_price_dollars": f"{1 - yp:.4f}", "is_taker": True,
            "fee_cost": fee, "created_time": t}


WIN = "KXNBAGAME-26DEC10OKCPHX-PHX"      # bought YES, won
SOLD = "KXNBAGAME-26NOV08NOPLAC-NOP"     # bought YES, sold early (NO fill nets it)
PARLAY = "KXMVECROSSCATEGORY-S2026ABC-R1"
AI = "KXLLM1-26DEC31-ANTHROPIC"
WNBA = "KXWNBAGAME-26JUL01LVANYL-LVA"
RAW = {
    "since": "2026-11-01",
    "fills": [
        fill("1", WIN, "yes", 20, "0.43", "2026-12-11T00:20:00Z"),        # 17:20 MST 12/10
        fill("2", SOLD, "yes", 20, "0.50", "2026-11-09T03:00:00Z"),
        fill("3", SOLD, "no", 20, "0.02", "2026-11-09T05:00:00Z"),       # sell YES at 0.02
        fill("4", PARLAY, "yes", 10, "0.50", "2026-11-09T01:00:00Z"),
        fill("5", AI, "yes", 10, "0.40", "2026-12-07T01:00:00Z"),
        fill("6", WNBA, "yes", 5, "0.50", "2026-11-10T01:00:00Z"),
    ],
    "settlements": [
        {"ticker": WIN, "event_ticker": "KXNBAGAME-26DEC10OKCPHX", "market_result": "yes", "yes_count_fp": "20.00",
         "yes_total_cost_dollars": "8.60", "no_count_fp": "0.00", "no_total_cost_dollars": "0", "revenue": 2000,
         "revenue_dollars": "20.0000", "settled_time": "2026-12-11T05:00:00Z", "fee_cost": "0.01"},
        {"ticker": SOLD, "event_ticker": "x", "market_result": "no", "yes_count_fp": "0.00", "no_count_fp": "0.00",
         "yes_total_cost_dollars": "0", "no_total_cost_dollars": "0", "revenue": 0, "revenue_dollars": "0.0000",
         "settled_time": "2026-11-09T06:00:00Z", "fee_cost": "0"},
    ],
    "historical_positions": [{"ticker": PARLAY, "realized_pnl_dollars": "9.10", "netting_enabled": True}],
    "markets": {
        WIN: {"ticker": WIN, "event_ticker": "KXNBAGAME-26DEC10OKCPHX", "title": "Phoenix wins", "yes_sub_title": "Phoenix"},
        SOLD: {"ticker": SOLD, "title": "New Orleans wins"},
        PARLAY: {"ticker": PARLAY, "title": "parlay", "mve_selected_legs": [
            {"event_ticker": "KXNBAGAME-26NOV08GSWSAS", "market_ticker": "KXNBAGAME-26NOV08GSWSAS-GSW", "side": "yes"}]},
        AI: {"ticker": AI, "title": "Best AI"},
        WNBA: {"ticker": WNBA, "title": "WNBA"},
    },
}


class NormalizeTests(unittest.TestCase):
    def setUp(self):
        self.fills, self.pos, self.excl = H.normalize(RAW)
        self.by = {p["ticker"]: p for p in self.pos}

    def test_filters_to_nba_including_nba_parlays(self):
        self.assertEqual(set(self.by), {WIN, SOLD, PARLAY})
        self.assertEqual({e["ticker"] for e in self.excl}, {AI, WNBA})
        self.assertEqual(self.by[PARLAY]["kind"], "parlay")

    def test_won_position(self):
        p = self.by[WIN]
        self.assertEqual((p["date_mst"], p["date_et"], p["first_fill_mst"]), ("2026-12-10", "2026-12-10", "17:20"))
        self.assertEqual((p["team"], p["side"], p["cost"], p["fees"], p["payout"], p["pnl"], p["result"]),
                         ("PHX", "yes", "8.60", "0.01", "20.00", "11.39", "won"))

    def test_sold_early_via_netting(self):
        p = self.by[SOLD]
        # bought 20 @0.50 = 10.00; sold 20 YES @0.02 = 0.40; payout 0
        self.assertEqual((p["cost"], p["sale_proceeds"], p["payout"], p["pnl"], p["result"], p["contracts"]),
                         ("10.00", "0.40", "0.00", "-9.62", "sold", "20.00"))
        self.assertEqual([f["action"] for f in self.fills if f["ticker"] == SOLD], ["open", "close"])

    def test_archived_position_pnl_fallback(self):
        p = self.by[PARLAY]
        self.assertEqual((p["source"], p["cost"], p["payout"], p["pnl"]), ("historical_position", "5.00", "14.10", "9.09"))

    def test_daily_summary_cumulative(self):
        d = H.daily_summary(self.pos)
        self.assertEqual([x["date_mst"] for x in d], ["2026-11-08", "2026-12-10"])
        self.assertEqual(d[-1]["cumulative_pnl"], round(-9.62 + 9.09 + 11.39, 2))


class FetchTests(unittest.TestCase):
    def test_fetch_dedupes_live_and_archive_fills_and_uses_only_get(self):
        f1 = fill("1", WIN, "yes", 20, "0.43", "2026-12-11T00:20:00Z")
        s = FakeSession({
            ("GET", "/historical/fills"): {"fills": [f1], "cursor": ""},
            ("GET", "/portfolio/fills"): {"fills": [f1], "cursor": ""},
            ("GET", "/portfolio/settlements"): {"settlements": [], "cursor": ""},
            ("GET", "/historical/positions"): {"market_positions": [], "event_positions": [], "cursor": ""},
            ("GET", f"/markets/{WIN}"): {"market": RAW["markets"][WIN]},
        })
        from cryptography.hazmat.primitives.asymmetric import ed25519
        c = KalshiClient("https://h/trade-api/v2", key_id="k", private_key=ed25519.Ed25519PrivateKey.generate(), session=s)
        raw = H.fetch(c, "2026-11-01")
        self.assertEqual(len(raw["fills"]), 1)
        self.assertTrue(all(x["method"] == "GET" for x in s.calls))
        self.assertEqual(s.calls[0]["params"]["min_ts"], H.since_ts("2026-11-01"))


LEDGER = """| 記錄日 | 市場 | 部位 | 成本 | 派彩 | 盈虧 | 備註 |
|---|---|---|---|---|---|---|
| 2026-11-08 | NOP 鵜鶘 @ LAC 快艇 | Yes · 鵜鶘 | $10.49 | $0.36 | −$10.13 | 賽中賣出 |
| 2026-11-08 | 3 場串關（獨行俠＋塞爾提克＋灰狼 都贏） | 串關 | $5.00 | $14.10 | +$9.10 | 全中 |
| 2026-12-10 | OKC 雷霆 @ PHX 太陽 | Yes · 太陽 (@42.6) | $20.00 | 待結 | — | 賽前 |
| 2026-11-30 | X @ Y | Yes · 湖人 | $10.00 | $0.00 | −$10.00 | ledger only |
"""


class LedgerTests(unittest.TestCase):
    def test_parse(self):
        rows = H.parse_ledger(LEDGER)
        self.assertEqual([(r["team"], r["kind"], r["cost"], r["payout"], r["pnl"]) for r in rows],
                         [("NOP", "game", 10.49, 0.36, -10.13), ("PARLAY", "parlay", 5.0, 14.1, 9.1),
                          ("PHX", "game", 20.0, None, None), ("LAL", "game", 10.0, 0.0, -10.0)])

    def test_diff_statuses(self):
        _, pos, _ = H.normalize(RAW)
        diff = {(r["team"], r["status"]) for r in H.diff_ledger(pos, H.parse_ledger(LEDGER))}
        self.assertIn(("PARLAY", "match"), diff)
        self.assertIn(("NOP", "amount_mismatch"), diff)        # 10.49 vs API 10.02 cost incl. fees
        self.assertIn(("PHX", "amount_mismatch"), diff)        # 20.00 vs 8.61 (fixture)
        self.assertIn(("LAL", "ledger_only"), diff)

    def test_run_writes_all_outputs_and_flags_missing_days(self):
        with tempfile.TemporaryDirectory() as d:
            lp = os.path.join(d, "wallet.md")
            with open(lp, "w") as f:
                f.write(LEDGER)
            H.run(RAW, os.path.join(d, "out"), lp)
            names = sorted(os.listdir(os.path.join(d, "out")))
            self.assertEqual(names, ["daily_summary.csv", "excluded.csv", "fills.csv", "ledger_diff.csv",
                                     "ledger_diff.md", "positions.csv"])
            with open(os.path.join(d, "out", "ledger_diff.md")) as f:
                md = f.read()
            self.assertIn("| 2026-11-30 |", md)

    def test_api_only_inside_memory_window_is_labelled(self):
        pos = [{"date_mst": "2026-11-26", "team": "BOS", "kind": "game", "cost_incl_fees": "10", "sale_proceeds": "0",
                "payout": "12", "pnl": "2", "ticker": "T", "result": "won"},
               {"date_mst": "2026-12-09", "team": "BOS", "kind": "game", "cost_incl_fees": "10", "sale_proceeds": "0",
                "payout": "0", "pnl": "-10", "ticker": "U", "result": "lost"}]
        st = sorted(r["status"] for r in H.diff_ledger(pos, []))
        self.assertEqual(st, ["api_only", "api_only_memory_md"])


if __name__ == "__main__":
    unittest.main()
