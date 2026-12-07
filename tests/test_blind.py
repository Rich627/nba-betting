import contextlib
import datetime
import io
import os
import random
from unittest.mock import patch

from engine import settle
from models import predict as M
from scripts import compare_blind
from scripts import run_scheduler as scheduler
from tests.helpers import DatabaseTest

NOW = datetime.datetime(2026, 11, 5, 18, tzinfo=datetime.timezone.utc)
LIVE = {"winner": "BOS", "win_prob": 0.8, "pred_home_score": 120, "pred_away_score": 105, "pred_total": 225}
BLIND = {"winner": "LAL", "win_prob": 0.6, "pred_home_score": 100, "pred_away_score": 104, "pred_total": 204}

GAME = {"home": "BOS", "away": "LAL", "home_name": "Boston Celtics", "away_name": "Los Angeles Lakers",
        "odds": "獨贏 塞爾提克 1.50 / 湖人 2.70 · 讓分 塞爾提克 -6.5 (1.91)",
        "modules_md": "  - injuries_rest_b2b: score=+0.10 conf=0.50 — rested\n"
                      "  - odds_value: score=+0.20 conf=0.40 — model 70% vs market 64%",
        "news": "  BOS: [2026-11-04] Tatum returns from ankle injury\n"
                "  LAL: [2026-11-04] Celtics opened as 6.5-point favorites, best bets for tonight"}


class BlindPromptTests(DatabaseTest):
    def test_blind_prompt_has_no_market_information(self):
        live = M.build_prompt(GAME)
        blind = M.build_prompt(M.blind_game(GAME), blind=True)
        self.assertIn("Current market", live)
        self.assertIn("1.50", live)
        for leak in ("Current market", "1.50", "-6.5", "odds_value", "favorites", "market 64%"):
            self.assertNotIn(leak, blind)
        # Everything else is identical.
        self.assertIn("Tatum returns", blind)
        self.assertIn("injuries_rest_b2b", blind)
        self.assertIn('"reasoning_zh"', blind)

    def test_blind_game_keeps_none_when_all_news_dropped(self):
        g = M.blind_game({**GAME, "news": "  LAL: Lakers are 3-point underdogs"})
        self.assertEqual(g["news"], "  none")
        self.assertEqual(M.blind_game({**GAME, "news": "  none"})["news"], "  none")

    def test_predict_all_blind_never_calls_the_live_prompt(self):
        with patch.object(M, "_fan_out", return_value={}) as fan:
            M.predict_all_blind(GAME, key="k")
        self.assertNotIn("Current market", fan.call_args[0][0])


class BlindRunTests(DatabaseTest):
    def setUp(self):
        super().setUp()
        self.contexts.enter_context(patch.object(scheduler, "utcnow", return_value=NOW))
        self.contexts.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.queued = self.contexts.enter_context(patch.object(scheduler, "queue_message"))
        self.game(tip=NOW + datetime.timedelta(hours=2))
        self.quote("b1", "h2h", "BOS", None, 1.5)
        self.quote("b1", "h2h", "LAL", None, 2.7)

    def run_pass(self, blind_effect, flag="1"):
        kwargs = {"side_effect": blind_effect} if isinstance(blind_effect, BaseException) else {"return_value": blind_effect}
        with patch.dict(os.environ, {"NBA_BLIND_RUN": flag}), \
             patch.object(scheduler.M, "predict_all", return_value={"GPT": LIVE}), \
             patch.object(scheduler.M, "predict_all_blind", **kwargs) as blind:
            scheduler.notification_pass(self.con, 3, False, False)
        return blind

    def test_blind_predictions_are_stored_apart_and_never_reach_live_output(self):
        blind = self.run_pass({"GPT": BLIND, "Claude": {"error": "timeout"}})
        blind.assert_called_once()
        rows = self.con.execute("SELECT model,pick,win_prob,market_home_prob FROM blind_predictions").fetchall()
        self.assertEqual([tuple(r)[:3] for r in rows], [("GPT", "LAL", 0.4)])
        self.assertAlmostEqual(rows[0]["market_home_prob"], 0.643, places=3)
        live = self.con.execute("SELECT model,win_prob FROM predictions").fetchall()
        self.assertEqual([tuple(r) for r in live], [("GPT", 0.8)])
        msg = self.queued.call_args[0][1]
        self.assertIn("勝率 80%", msg)              # live consensus only
        self.assertNotIn("40%", msg)
        self.assertNotIn("blind", msg.lower())
        self.assertIsNotNone(self.con.execute("SELECT notified_at FROM games").fetchone()[0])

    def test_blind_failure_never_breaks_the_live_sweep(self):
        self.run_pass(RuntimeError("openrouter down"))
        self.queued.assert_called_once()
        self.assertIsNotNone(self.con.execute("SELECT notified_at FROM games").fetchone()[0])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM blind_predictions").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM predictions").fetchone()[0], 1)

    def test_malformed_blind_output_never_breaks_the_live_sweep(self):
        self.run_pass("not a dict")
        self.queued.assert_called_once()
        self.assertIsNotNone(self.con.execute("SELECT notified_at FROM games").fetchone()[0])

    def test_flag_off_skips_the_blind_run(self):
        blind = self.run_pass({"GPT": BLIND}, flag="0")
        blind.assert_not_called()
        self.queued.assert_called_once()
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM blind_predictions").fetchone()[0], 0)

    def test_blind_is_settled_without_touching_wallets(self):
        self.run_pass({"GPT": BLIND})
        self.con.execute("UPDATE games SET status='final', home_score=110, away_score=100")
        self.con.commit()
        scheduler.settlement_pass(self.con, False)
        b = self.con.execute("SELECT home_won, settled_at FROM blind_predictions").fetchone()
        self.assertEqual(b["home_won"], 1)
        self.assertIsNotNone(b["settled_at"])
        self.assertEqual([tuple(r)[:3] for r in self.con.execute("SELECT model,bets,wins FROM model_record")],
                         [("GPT", 1, 1)])
        self.assertEqual(settle.settle_blind(self.con), 0)   # idempotent


class WeightTests(DatabaseTest):
    MODELS = ["Claude", "GPT", "GLM"]

    def seed(self, n, probs):
        """n final games, home always wins; probs(model, i) -> home win prob."""
        for i in range(n):
            gid = f"g{i}"
            self.con.execute(
                "INSERT INTO games(game_id,home_team,away_team,status,home_score,away_score) "
                "VALUES(?,?,?,'final',110,100)", (gid, "BOS", "LAL"))
            for m in self.MODELS:
                self.con.execute("INSERT INTO predictions(game_id,model,market,pick,win_prob) "
                                 "VALUES(?,?,'moneyline','BOS',?)", (gid, m, probs(m, i)))
        self.con.commit()

    def test_too_few_games_is_uniform(self):
        self.seed(99, lambda m, i: 0.9 if m == "Claude" else 0.5)
        self.assertEqual(settle.weights_from_record(self.con), {})

    def test_wallet_pnl_no_longer_drives_weights(self):
        rnd = random.Random(7)
        self.seed(150, lambda m, i: rnd.uniform(0.55, 0.7))
        self.con.executemany("INSERT INTO model_record(model,bets,wins,pnl) VALUES(?,?,?,?)",
                             [("Claude", 211, 143, -489), ("GPT", 213, 142, -803), ("GLM", 212, 139, -1051)])
        self.assertEqual(settle.weights_from_record(self.con), {})

    def test_significantly_better_and_worse_models_deviate_within_caps(self):
        rnd = random.Random(3)
        self.seed(150, lambda m, i: {"Claude": 0.85, "GPT": 0.65, "GLM": 0.45}[m] + rnd.uniform(-0.05, 0.05))
        w = settle.weights_from_record(self.con)
        self.assertEqual(set(w), set(self.MODELS))
        self.assertGreater(w["Claude"], 1.0)
        self.assertLess(w["GLM"], 1.0)
        self.assertTrue(all(0.5 <= v <= 1.5 for v in w.values()))


class CompareBlindTests(DatabaseTest):
    def test_report_counts_only_settled_games_with_both_variants(self):
        for i, (live_p, blind_p, mk, won) in enumerate([(0.7, 0.6, 0.65, 1), (0.4, 0.5, 0.45, 0), (0.6, 0.55, 0.6, 1)]):
            gid = f"g{i}"
            self.con.execute("INSERT INTO predictions(game_id,model,market,pick,win_prob) "
                             "VALUES(?,'GPT','moneyline','BOS',?)", (gid, live_p))
            self.con.execute("INSERT INTO blind_predictions(game_id,model,market,win_prob,market_home_prob,home_won,"
                             "settled_at) VALUES(?,'GPT','moneyline',?,?,?,'x')", (gid, blind_p, mk, won))
        self.con.execute("INSERT INTO blind_predictions(game_id,model,market,win_prob,market_home_prob) "
                         "VALUES('unsettled','GPT','moneyline',0.5,0.5)")
        rows = compare_blind.collect(self.con)
        self.assertEqual(len(rows), 3)
        out = compare_blind.report(rows)
        self.assertIn("n=3", out)
        self.assertIn("Brier  blind consensus 0.2042", out)
        self.assertIn("corr(blind consensus, market)", out)

    def test_report_without_data(self):
        self.assertIn("no settled games", compare_blind.report(compare_blind.collect(self.con)))
