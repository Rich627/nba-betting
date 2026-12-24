import contextlib
import datetime
import io
import os
from unittest.mock import patch

from kalshi import autobet as AB
from kalshi.client import KalshiClient
from kalshi.config import Config
from scripts import run_scheduler as scheduler
from tests.helpers import DatabaseTest
from tests.kalshi_fakes import FakeSession, market

NOW = datetime.datetime(2026, 12, 21, 22, tzinfo=datetime.timezone.utc)
TIP = NOW + datetime.timedelta(minutes=45)   # inside the 60-30 min order window
GID = "2026-12-21_PHI@PHX"
TICKER = "KXNBAGAME-26DEC21PHIPHX-PHX"
BASE = "https://external-api.kalshi.com/trade-api/v2"


def card(team="PHX", p=62, agree=7, n=7, gid=GID, tip=TIP, cfg=None):
    home, away = "PHX", "PHI"
    hp = p / 100 if team == home else 1 - p / 100
    return AB.card_from_consensus(gid, home, away, {"home_win_prob": hp, "agreement": agree / n, "n_models": n},
                                  tip.strftime("%Y-%m-%dT%H:%M:%SZ"), cfg or Config())


class TierTests(DatabaseTest):
    cfg = Config()

    def tier(self, p, ask):
        t = AB.choose_tier(p, ask, self.cfg)
        return t and (t["stake"], t["limit_cents"], t["count"])

    def test_boundaries(self):
        p = 62
        self.assertEqual(self.tier(p, 50), (20, 57, 35))          # A < P-5
        self.assertEqual(self.tier(p, 57), (20, 57, 35))          # A == P-5 -> $20
        self.assertEqual(self.tier(p, 58), (10, 62, 16))          # just above P-5 -> $10
        self.assertEqual(self.tier(p, 62), (10, 62, 16))          # A == P -> $10
        self.assertEqual(self.tier(p, 63), (5, 67, 7))            # just above P -> $5
        self.assertEqual(self.tier(p, 67), (5, 67, 7))            # A == P+5 -> $5
        self.assertIsNone(self.tier(p, 68))                       # A > P+5 -> no bet

    def test_limit_capped_at_99_and_config_tiers(self):
        self.assertEqual(self.tier(97, 99), (5, 99, 5))
        cfg = Config.from_env({"KALSHI_TIERS": "-3:30,2:15", "KALSHI_DAILY_CAP_USD": "40"})
        self.assertEqual(cfg.tiers, ((-3, 30.0), (2, 15.0)))
        self.assertEqual(cfg.daily_cap_usd, 40.0)
        self.assertEqual(AB.choose_tier(60, 62, cfg)["stake"], 15.0)

    def test_skip_rules(self):
        self.assertIsNotNone(card(p=55)["skip"])                  # P <= 55 -> skip
        self.assertIsNone(card(p=56)["skip"])
        self.assertIsNotNone(card(agree=5, n=7)["skip"])          # 5/7 split -> skip
        self.assertIsNotNone(card(agree=5, n=6)["skip"])          # 5/6 split -> skip
        self.assertIsNone(card(agree=6, n=7)["skip"])
        self.assertIsNone(card(agree=6, n=6)["skip"])
        c = card(team="PHI", p=60)
        self.assertEqual((c["team"], c["p"]), ("PHI", 60))

    def test_mode_defaults_off_and_unknown_is_off(self):
        self.assertEqual(Config.from_env({}).mode, "off")
        self.assertEqual(Config.from_env({"KALSHI_MODE": "LIVE!"}).mode, "off")
        self.assertFalse(Config.from_env({"KALSHI_MODE": "live", "KALSHI_LIVE_CONFIRM": "true"}).live_confirm)

    def test_tickers(self):
        self.assertEqual(AB.event_ticker("2026-12-27_UTA@SAC"), "KXNBAGAME-26DEC27UTASAC")
        self.assertEqual(AB.market_ticker(GID, "PHX"), TICKER)
        self.assertEqual(AB.client_order_id(GID), "nba-auto-20261221-PHI-PHX")


class DryRunTests(DatabaseTest):
    def setUp(self):
        super().setUp()
        self.cfg = Config(mode="dry_run")
        self.session = FakeSession({("GET", f"/markets/{TICKER}"): market(TICKER, "0.5500")})
        self.client = KalshiClient(BASE, session=self.session)

    def run_eval(self, c=None, cfg=None):
        return AB.evaluate(self.con, c or card(), cfg or self.cfg, self.client, NOW,
                           trader_factory=lambda cfg: self.fail("dry_run must not build a trading client"))

    def test_dry_run_logs_and_never_calls_order_endpoint(self):
        line = self.run_eval()
        row = AB.get_row(self.con, GID, "dry_run")
        self.assertEqual((row["status"], row["tier"], row["stake_usd"], row["limit_cents"], row["count"], row["ask_cents"]),
                         ("dry_run", 1, 20.0, 57, 35, 55))
        self.assertIn("模擬", line)
        self.assertIn("太陽", line)
        self.assertEqual(self.session.posts(), [])
        self.assertTrue(all(c["method"] == "GET" for c in self.session.calls))

    def test_idempotent_one_bet_per_game(self):
        self.run_eval()
        n_calls = len(self.session.calls)
        self.assertIsNone(self.run_eval())
        self.assertEqual(len(self.session.calls), n_calls)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM auto_bets").fetchone()[0], 1)

    def test_card_skip_and_price_skip(self):
        self.assertIsNone(self.run_eval(card(p=55)))
        self.assertEqual(AB.get_row(self.con, GID, "dry_run")["status"], "skipped")
        self.assertEqual(self.session.calls, [])                  # card skip: no market lookup
        self.session.routes[("GET", f"/markets/{TICKER}")] = market(TICKER, "0.6800")
        line = self.run_eval(card(p=62))
        self.assertIn("不買", line)
        self.assertEqual(AB.get_row(self.con, GID, "dry_run")["status"], "skipped")
        # a skipped game may still be bet later (e.g. after a re-check)
        self.session.routes[("GET", f"/markets/{TICKER}")] = market(TICKER, "0.6000")
        self.run_eval(card(p=62))
        self.assertEqual(AB.get_row(self.con, GID, "dry_run")["status"], "dry_run")

    def test_daily_cap(self):
        cfg = Config(mode="dry_run", daily_cap_usd=25.0)
        self.run_eval(cfg=cfg)                                    # $19.95
        gid2 = "2026-12-21_BOS@LAL"
        t2 = "KXNBAGAME-26DEC21BOSLAL-LAL"
        self.session.routes[("GET", f"/markets/{t2}")] = market(t2, "0.5000")
        c2 = AB.card_from_consensus(gid2, "LAL", "BOS", {"home_win_prob": 0.7, "agreement": 1, "n_models": 7},
                                    TIP.strftime("%Y-%m-%dT%H:%M:%SZ"), cfg)
        line = AB.evaluate(self.con, c2, cfg, self.client, NOW)
        self.assertIn("上限", line)
        self.assertEqual(AB.get_row(self.con, gid2, "dry_run")["status"], "skipped")

    def test_no_order_too_close_to_tip(self):
        self.assertIsNone(self.run_eval(card(tip=NOW + datetime.timedelta(seconds=30))))
        self.assertEqual(AB.get_row(self.con, GID, "dry_run")["reason"], "too close to tip-off")

    def test_dry_run_cancel_on_flip(self):
        self.run_eval()
        line = AB.reconcile(self.con, GID, card(team="PHI", p=60), self.cfg, self.client, NOW,
                            trader_factory=lambda cfg: self.fail("no trading client in dry_run"))
        self.assertIn("模擬取消", line)
        self.assertEqual(AB.get_row(self.con, GID, "dry_run")["status"], "canceled")
        # never replaced by a bet on the new side
        self.assertIsNone(AB.reconcile(self.con, GID, card(team="PHI", p=70), self.cfg, self.client, NOW))
        self.assertEqual(self.session.posts(), [])


class FakeTrader:
    def __init__(self, existing=None, create_exc=None):
        self.existing, self.create_exc = existing, create_exc
        self.created, self.canceled = [], []

    def get_market(self, ticker):
        return market(ticker, "0.6000")["market"]

    def find_order(self, ticker, coid):
        return self.existing

    def create_order(self, ticker, price_cents, count, coid, exp):
        if self.create_exc:
            raise self.create_exc
        self.created.append((ticker, price_cents, count, coid, exp))
        self.existing = {"order_id": "o-1", "client_order_id": coid}
        return {"order_id": "o-1", "fill_count": "0.00", "remaining_count": f"{count}.00"}

    def cancel_order(self, order_id, ticker):
        self.canceled.append((order_id, ticker))
        return {"order_id": order_id, "reduced_by": "16.00"}


class LiveTests(DatabaseTest):
    def setUp(self):
        super().setUp()
        self.cfg = Config(mode="live", live_confirm=True)
        self.trader = FakeTrader()

    def ev(self, c=None, cfg=None):
        return AB.evaluate(self.con, c or card(), cfg or self.cfg, None, NOW, trader_factory=lambda cfg: self.trader)

    def test_live_requires_confirm(self):
        line = self.ev(cfg=Config(mode="live", live_confirm=False))
        self.assertIn("KALSHI_LIVE_CONFIRM", line)
        self.assertEqual(AB.get_row(self.con, GID, "live")["status"], "blocked")
        self.assertEqual(self.trader.created, [])

    def test_live_requires_keychain(self):
        from kalshi.client import CredentialsMissing

        def no_creds(cfg):
            raise CredentialsMissing("none")
        line = AB.evaluate(self.con, card(), self.cfg, None, NOW, trader_factory=no_creds)
        self.assertIn("Kalshi 金鑰", line)
        self.assertEqual(AB.get_row(self.con, GID, "live")["status"], "blocked")

    def test_real_trading_client_refused_without_confirm(self):
        from kalshi.client import OrdersDisabled
        with self.assertRaises(OrdersDisabled):
            AB.trading_client(Config(mode="dry_run"))
        with self.assertRaises(OrdersDisabled):
            AB.trading_client(Config(mode="live", live_confirm=False))

    def test_live_places_limit_at_tier_ceiling_expiring_at_tip(self):
        line = self.ev()                                          # P 62, ask 60 -> $10 tier at 62
        self.assertIn("已下單", line)
        self.assertEqual(self.trader.created, [(TICKER, 62, 16, "nba-auto-20261221-PHI-PHX", int(TIP.timestamp()))])
        row = AB.get_row(self.con, GID, "live")
        self.assertEqual((row["status"], row["order_id"], row["remaining_count"]), ("placed", "o-1", 16.0))
        self.assertIsNone(self.ev())                              # idempotent
        self.assertEqual(len(self.trader.created), 1)

    def test_existing_client_order_id_is_not_resubmitted(self):
        self.trader.existing = {"order_id": "o-old"}
        self.ev()
        self.assertEqual(self.trader.created, [])
        self.assertEqual(AB.get_row(self.con, GID, "live")["order_id"], "o-old")

    def test_timeout_marks_unknown_and_never_resubmits(self):
        from kalshi.client import KalshiError
        self.trader.create_exc = KalshiError(503, "unavailable", "busy")
        self.assertIn("不明", self.ev())
        self.assertEqual(AB.get_row(self.con, GID, "live")["status"], "unknown")
        self.trader.create_exc = None
        self.ev()
        self.assertEqual(self.trader.created, [])

    def test_cancel_on_flip_withdraw_and_reprice(self):
        recheck = lambda c: AB.reconcile(self.con, GID, c, self.cfg, None, NOW, trader_factory=lambda cfg: self.trader)  # noqa: E731
        self.ev()
        self.assertIsNone(recheck(card(p=63)))                    # same winner, higher P: keep
        self.assertEqual(self.trader.canceled, [])
        line = recheck(card(team="PHI", p=58))                    # winner flipped
        self.assertIn("已取消", line)
        self.assertEqual(self.trader.canceled, [("o-1", TICKER)])
        self.assertEqual(AB.get_row(self.con, GID, "live")["status"], "canceled")
        self.assertIsNone(recheck(card(team="PHI", p=70)))        # never a second bet
        self.assertEqual(len(self.trader.created), 1)

    def test_withdrawn_or_lower_ceiling_cancels(self):
        for new_card, expect in ((None, "撤回"), (card(p=55), "跳過"), (card(p=60), "超過新上限")):
            with self.subTest(expect=expect):
                self.con.execute("DELETE FROM auto_bets")
                self.trader = FakeTrader()
                self.ev()                                         # $10 tier, limit 62
                line = AB.reconcile(self.con, GID, new_card, self.cfg, None, NOW,
                                    trader_factory=lambda cfg: self.trader)
                self.assertIn(expect, line)
                self.assertEqual(len(self.trader.canceled), 1)


class SchedulerHookTests(DatabaseTest):
    GOOD = {"winner": "BOS", "win_prob": 0.8, "pred_home_score": 120, "pred_away_score": 105, "pred_total": 225}

    def setUp(self):
        super().setUp()
        self.contexts.enter_context(patch.object(scheduler, "utcnow", return_value=NOW))
        self.contexts.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.queued = self.contexts.enter_context(patch.object(scheduler, "queue_message"))
        scheduler._CARDS.clear()

    def test_off_by_default_no_kalshi_calls(self):
        self.game(gid="2026-12-21_LAL@BOS", tip=TIP)
        with patch.object(scheduler.M, "predict_all", return_value={f"M{i}": self.GOOD for i in range(7)}), \
                patch.object(AB, "public_client", side_effect=AssertionError("no Kalshi call when off")):
            scheduler.notification_pass(self.con, 3, False, False)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM auto_bets").fetchone()[0], 0)
        self.assertEqual(self.queued.call_count, 1)

    def test_dry_run_after_card_and_cancel_after_recheck_flip(self):
        gid = self.game(gid="2026-12-21_LAL@BOS", tip=TIP)["game_id"]
        t = AB.market_ticker(gid, "BOS")
        session = FakeSession({("GET", f"/markets/{t}"): market(t, "0.7000")})
        client = KalshiClient(BASE, session=session)
        with patch.dict(os.environ, {"KALSHI_MODE": "dry_run"}), \
                patch.object(AB, "public_client", return_value=client), \
                patch.object(scheduler.M, "predict_all", return_value={f"M{i}": self.GOOD for i in range(7)}):
            scheduler.notification_pass(self.con, 3, False, False)
            row = AB.get_row(self.con, gid, "dry_run")
            self.assertEqual((row["team"], row["p"], row["status"], row["limit_cents"]), ("BOS", 80, "dry_run", 75))
            sections = [c.args[0] for c in self.queued.call_args_list]
            self.assertIn("Kalshi 自動下單", sections)
            self.assertEqual(self.queued.call_args_list[-1].kwargs["task"], "nba-kalshi")
            # re-check re-run that fails: recheck_pass drops the card before re-running and
            # only a successful re-run sets a new one -> withdrawn -> resting order canceled
            scheduler._CARDS.pop(gid)
            scheduler.autobet_pass(self.con, [gid], False, recheck=True)
        self.assertEqual(AB.get_row(self.con, gid, "dry_run")["status"], "canceled")
        self.assertEqual(session.posts(), [])


class RecheckFlipTests(DatabaseTest):
    """End to end through scheduler.recheck_pass: an injury flips the winner -> cancel."""
    GOOD = {"winner": "BOS", "win_prob": 0.8, "pred_home_score": 120, "pred_away_score": 105, "pred_total": 225}
    FLIP = {"winner": "LAL", "win_prob": 0.6, "pred_home_score": 105, "pred_away_score": 110, "pred_total": 215}

    def setUp(self):
        super().setUp()
        self.contexts.enter_context(patch.object(scheduler, "utcnow", return_value=NOW))
        self.contexts.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.queued = self.contexts.enter_context(patch.object(scheduler, "queue_message"))
        self.contexts.enter_context(patch.dict(os.environ, {"OPENROUTER_API_KEY": "k", "KALSHI_MODE": "dry_run"}))
        self.con.execute("INSERT INTO player_season_stats(player_key,player,team,gp,avg_min,avg_pts,as_of) "
                         "VALUES('jaylen brown','Jaylen Brown','BOS',8,34,25,'x')")
        scheduler._CARDS.clear()
        self.gid = self.game(gid="2026-12-21_LAL@BOS", tip=NOW + datetime.timedelta(minutes=45))["game_id"]
        t = AB.market_ticker(self.gid, "BOS")
        self.session = FakeSession({("GET", f"/markets/{t}"): market(t, "0.7000")})
        self.contexts.enter_context(patch.object(AB, "public_client",
                                                 return_value=KalshiClient(BASE, session=self.session)))

    def set_status(self, status):
        self.con.execute("DELETE FROM official_injuries")
        self.con.execute(
            "INSERT INTO official_injuries(team,player,status,reason,matchup,game_date,report,report_label) "
            "VALUES('BOS','Jaylen Brown',?,'knee','LAL@BOS','12/21/2026','r','label')", (status,))
        self.con.commit()

    def test_injury_flip_cancels_resting_order(self):
        self.set_status("Questionable")
        with patch.object(scheduler.M, "predict_all", return_value={f"M{i}": self.GOOD for i in range(7)}):
            scheduler.notification_pass(self.con, 3, False, False)
        self.assertEqual(AB.get_row(self.con, self.gid, "dry_run")["status"], "dry_run")
        self.set_status("Out")
        later = NOW + datetime.timedelta(minutes=25)              # tip in 20 min: re-check window
        with patch.object(scheduler.M, "predict_all", return_value={f"M{i}": self.FLIP for i in range(7)}), \
                patch.object(scheduler, "utcnow", return_value=later):
            scheduler.recheck_pass(self.con, False, refresh_odds=lambda: None)
        row = AB.get_row(self.con, self.gid, "dry_run")
        self.assertEqual(row["status"], "canceled")
        self.assertIn("勝方翻成", row["reason"])
        self.assertEqual(self.queued.call_args_list[-1].kwargs.get("task"), "nba-kalshi")
        self.assertEqual(self.session.posts(), [])


class OrderWindowTests(DatabaseTest):
    """2026-12-24: orders only 60-30 min before tip-off; earlier cards are deferred."""
    FAR_TIP = NOW + datetime.timedelta(hours=2)

    def setUp(self):
        super().setUp()
        self.contexts.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.cfg = Config(mode="dry_run")
        self.session = FakeSession({("GET", f"/markets/{TICKER}"): market(TICKER, "0.5500")})
        self.client = KalshiClient(BASE, session=self.session)
        self.no_trader = lambda cfg: self.fail("dry_run must not build a trading client")

    def at(self, minutes_before_tip, tip=None):
        return (tip or self.FAR_TIP) - datetime.timedelta(minutes=minutes_before_tip)

    def ev(self, now, tip=None, c=None):
        return AB.evaluate(self.con, c or card(tip=tip or self.FAR_TIP), self.cfg, self.client, now,
                           trader_factory=self.no_trader)

    def deferred(self, now):
        return AB.process_deferred(self.con, self.cfg, self.client, now, trader_factory=self.no_trader)

    def test_config_defaults_env_and_invalid(self):
        self.assertEqual((Config().min_minutes_before_tip, Config().max_minutes_before_tip), (30, 60))
        c = Config.from_env({})
        self.assertEqual((c.min_minutes_before_tip, c.max_minutes_before_tip), (30, 60))
        c = Config.from_env({"KALSHI_MIN_MINUTES_BEFORE_TIP": "20", "KALSHI_MAX_MINUTES_BEFORE_TIP": "45"})
        self.assertEqual((c.min_minutes_before_tip, c.max_minutes_before_tip), (20, 45))
        for lo, hi in (("60", "30"), ("x", "60"), ("-5", "60"), ("30", "30")):
            c = Config.from_env({"KALSHI_MIN_MINUTES_BEFORE_TIP": lo, "KALSHI_MAX_MINUTES_BEFORE_TIP": hi})
            self.assertEqual((c.min_minutes_before_tip, c.max_minutes_before_tip), (30, 60), (lo, hi))

    def test_window_boundaries_inclusive(self):
        tip = self.FAR_TIP
        for minutes, state in ((61, "early"), (60.5, "early"), (60, "open"), (45, "open"),
                               (30, "open"), (29.5, "passed"), (5, "passed")):
            with self.subTest(minutes=minutes):
                now = tip - datetime.timedelta(minutes=minutes)
                self.assertEqual(AB.window_state(tip, now, self.cfg)[0], state)

    def test_early_card_is_deferred_then_placed_once_window_opens(self):
        self.assertIsNone(self.ev(self.at(120)))                  # sweep 2h before tip
        row = AB.get_row(self.con, GID, "dry_run")
        self.assertEqual((row["status"], row["team"], row["p"]), ("deferred", "PHX", 62))
        self.assertIn("bet window opens", row["reason"])
        self.assertEqual(self.session.calls, [])                  # no market lookup while deferred
        self.game(gid=GID, tip=self.FAR_TIP)
        self.assertEqual(self.deferred(self.at(75)), [])          # re-check 75 min out: still early
        self.assertEqual(AB.get_row(self.con, GID, "dry_run")["status"], "deferred")
        lines = self.deferred(self.at(50))                        # window open
        self.assertEqual(len(lines), 1)
        self.assertIn("模擬", lines[0])
        row = AB.get_row(self.con, GID, "dry_run")
        self.assertEqual((row["status"], row["tier"], row["limit_cents"], row["count"]), ("dry_run", 1, 57, 35))
        n_calls = len(self.session.calls)
        self.assertEqual(self.deferred(self.at(35)), [])          # dedup: never a second bet
        self.assertIsNone(self.ev(self.at(35)))
        self.assertEqual(len(self.session.calls), n_calls)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM auto_bets").fetchone()[0], 1)
        self.assertEqual(self.session.posts(), [])

    def test_card_first_seen_after_window_is_skipped(self):
        self.assertIsNone(self.ev(self.at(20)))
        row = AB.get_row(self.con, GID, "dry_run")
        self.assertEqual(row["status"], "skipped")
        self.assertIn("bet window passed", row["reason"])
        self.assertEqual(self.session.calls, [])

    def test_deferred_missed_window_is_skipped_with_reason(self):
        self.ev(self.at(120))
        self.game(gid=GID, tip=self.FAR_TIP)
        self.assertEqual(self.deferred(self.at(10)), [])
        row = AB.get_row(self.con, GID, "dry_run")
        self.assertEqual(row["status"], "skipped")
        self.assertIn("bet window passed", row["reason"])
        self.assertEqual(self.session.calls, [])

    def test_deferred_follows_moved_tipoff_and_postponement(self):
        self.ev(self.at(120))
        later_tip = self.FAR_TIP + datetime.timedelta(hours=1)
        self.game(gid=GID, tip=later_tip)
        self.assertEqual(self.deferred(self.at(50)), [])          # old window, but tip moved +1h
        row = AB.get_row(self.con, GID, "dry_run")
        self.assertEqual((row["status"], row["tip_utc"]), ("deferred", later_tip.strftime("%Y-%m-%dT%H:%M:%SZ")))
        self.assertEqual(len(self.deferred(self.at(50, later_tip))), 1)
        self.con.execute("DELETE FROM auto_bets")
        self.ev(self.at(120))
        self.con.execute("UPDATE games SET status='postponed' WHERE game_id=?", (GID,))
        self.assertEqual(self.deferred(self.at(50, later_tip)), [])
        self.assertIn("no longer scheduled", AB.get_row(self.con, GID, "dry_run")["reason"])

    def test_withdrawn_card_clears_deferred_row(self):
        self.ev(self.at(120))
        self.assertIsNone(AB.reconcile(self.con, GID, None, self.cfg, self.client, self.at(100)))
        row = AB.get_row(self.con, GID, "dry_run")
        self.assertEqual(row["status"], "skipped")
        self.game(gid=GID, tip=self.FAR_TIP)
        self.assertEqual(self.deferred(self.at(50)), [])          # nothing left to place

    def test_rerun_card_replaces_deferred_card(self):
        self.ev(self.at(120))
        AB.reconcile(self.con, GID, card(team="PHI", p=58, tip=self.FAR_TIP), self.cfg, self.client, self.at(100))
        row = AB.get_row(self.con, GID, "dry_run")
        self.assertEqual((row["status"], row["team"], row["p"]), ("deferred", "PHI", 58))

    def test_live_deferred_order_expires_at_tip(self):
        cfg = Config(mode="live", live_confirm=True)
        trader = FakeTrader()
        AB.evaluate(self.con, card(tip=self.FAR_TIP), cfg, None, self.at(120), trader_factory=lambda c: trader)
        self.assertEqual(trader.created, [])
        self.game(gid=GID, tip=self.FAR_TIP)
        lines = AB.process_deferred(self.con, cfg, None, self.at(40), trader_factory=lambda c: trader)
        self.assertIn("已下單", lines[0])
        self.assertEqual(trader.created, [(TICKER, 62, 16, "nba-auto-20261221-PHI-PHX", int(self.FAR_TIP.timestamp()))])
        self.assertEqual(AB.process_deferred(self.con, cfg, None, self.at(35), trader_factory=lambda c: trader), [])
        self.assertEqual(len(trader.created), 1)

    def test_off_mode_does_nothing(self):
        self.assertEqual(AB.process_deferred(self.con, Config(), self.client, NOW), [])


class SchedulerDeferredTests(DatabaseTest):
    GOOD = SchedulerHookTests.GOOD

    def setUp(self):
        super().setUp()
        self.contexts.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.queued = self.contexts.enter_context(patch.object(scheduler, "queue_message"))
        scheduler._CARDS.clear()

    def test_sweep_defers_and_later_run_places(self):
        tip = NOW + datetime.timedelta(hours=2)
        gid = self.game(gid="2026-12-21_LAL@BOS", tip=tip)["game_id"]
        t = AB.market_ticker(gid, "BOS")
        session = FakeSession({("GET", f"/markets/{t}"): market(t, "0.7000")})
        client = KalshiClient(BASE, session=session)
        with patch.dict(os.environ, {"KALSHI_MODE": "dry_run"}), \
                patch.object(AB, "public_client", return_value=client), \
                patch.object(scheduler.M, "predict_all", return_value={f"M{i}": self.GOOD for i in range(7)}):
            with patch.object(scheduler, "utcnow", return_value=NOW):
                scheduler.notification_pass(self.con, 3, False, False)
                scheduler.deferred_autobet_pass(self.con, False)
            self.assertEqual(AB.get_row(self.con, gid, "dry_run")["status"], "deferred")
            sections = [c.args[0] for c in self.queued.call_args_list]
            self.assertEqual(sections, ["賽前分析"])               # pre-game card unchanged, no Kalshi line yet
            with patch.object(scheduler, "utcnow", return_value=tip - datetime.timedelta(minutes=55)):
                scheduler.deferred_autobet_pass(self.con, False)
        row = AB.get_row(self.con, gid, "dry_run")
        self.assertEqual((row["status"], row["team"], row["limit_cents"]), ("dry_run", "BOS", 75))
        self.assertEqual(self.queued.call_args_list[-1].kwargs["task"], "nba-kalshi")
        self.assertEqual(session.posts(), [])

    def test_scheduler_dry_run_flag_never_evaluates_deferred(self):
        with patch.dict(os.environ, {"KALSHI_MODE": "dry_run"}), \
                patch.object(AB, "process_deferred", side_effect=AssertionError("not with --dry-run")):
            scheduler.deferred_autobet_pass(self.con, True)
