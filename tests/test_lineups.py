import contextlib
import datetime
import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import patch

from data import fetch_lineups as F
from features import lineups as LU
from models import predict as M
from scripts import run_scheduler as scheduler
from tests.helpers import DatabaseTest

# Real NBA.com payload from 2026-12-12 (MIL@MEM confirmed, ORL@PHI projected) plus one
# synthetic game whose lineups are not posted yet (empty player lists).
SAMPLE = json.loads((Path(__file__).parent / "fixtures" / "daily_lineups_20261212.json").read_text())
NOW = datetime.datetime(2026, 11, 7, 0, 5, tzinfo=datetime.timezone.utc)   # 19:05 ET on 11/06
DAY = "2026-11-06"
GOOD = {"winner": "BOS", "win_prob": 0.7, "pred_home_score": 118, "pred_away_score": 108, "pred_total": 226}
REGULARS = ["Alpha One", "Bravo Two", "Charlie Three", "Delta Four", "Echo Five"]


def _player(name, pos="", status="Expected", roster="Active"):
    first, last = name.split(" ", 1)
    return {"personId": abs(hash(name)) % 10 ** 6, "firstName": first, "lastName": last, "playerName": name,
            "lineupStatus": status, "position": pos, "rosterStatus": roster, "timestamp": "2026-11-06T18:30:00"}


def payload(bos_five, status="Expected", bos_bench=(), lal_five=("L1 Guard", "L2 Guard", "L3 Wing", "L4 Wing", "L5 Big")):
    pos = ["PG", "SG", "SF", "PF", "C"]
    bos = [_player(n, p, status) for n, p in zip(bos_five, pos)] + [_player(n, "", status, r) for n, r in bos_bench]
    return {"games": [{"gameId": "0022600100", "gameStatus": 1, "gameStatusText": "7:00 pm ET",
                       "homeTeam": {"teamAbbreviation": "BOS", "players": bos},
                       "awayTeam": {"teamAbbreviation": "LAL", "players": [_player(n, p) for n, p in zip(lal_five, pos)]}}]}


class ParseTests(DatabaseTest):
    def test_parses_projected_confirmed_and_unposted_games(self):
        rows = F.parse(SAMPLE)
        by_team = {}
        for r in rows:
            by_team.setdefault(r["team"], []).append(r)
        self.assertEqual(set(by_team), {"MEM", "MIL", "PHI", "ORL"})      # unposted game -> no rows
        phi = by_team["PHI"]
        self.assertEqual(len(phi), 5)
        self.assertTrue(all(r["starter"] and r["lineup_status"] == "Expected" for r in phi))
        self.assertEqual((phi[0]["opponent"], phi[0]["is_home"], phi[0]["nba_game_id"]), ("ORL", 1, "0022600343"))
        mem = by_team["MEM"]
        self.assertEqual(sum(r["starter"] for r in mem), 5)                # the five have a position
        self.assertIn("Zach Edey", [r["player"] for r in mem if r["starter"]])
        inactive = {r["player"] for r in mem if r["roster_status"] == "Inactive"}
        self.assertIn("Ty Jerome", inactive)
        self.assertFalse(any(r["starter"] for r in mem if r["roster_status"] == "Inactive"))
        jak = next(r for r in by_team["MIL"] if r["player"].startswith("Kasparas"))
        self.assertEqual(jak["player_key"], "kasparas jakucionis")          # accent-insensitive key

    def test_fetch_stores_and_not_posted_keeps_previous_rows(self):
        with patch.object(F, "_get", return_value=SAMPLE):
            n, note = F.fetch(self.con, "2026-12-12")
        self.assertEqual(n, len(F.parse(SAMPLE)))
        self.assertEqual(note, "4 teams, 2 confirmed")
        with patch.object(F, "_get", return_value=None):
            self.assertEqual(F.fetch(self.con, "2026-12-12"), (0, "not posted"))
        with patch.object(F, "_get", return_value={"games": []}):
            self.assertEqual(F.fetch(self.con, "2026-12-12"), (0, "no lineups listed yet"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM starting_lineups").fetchone()[0], n)

    def test_redirect_to_the_error_page_means_not_posted(self):
        err = urllib.error.HTTPError("u", 302, "Moved", {"Location": "https://stats.nba.com/error/"}, None)

        class Opener:
            def open(self, *a, **kw):
                raise err
        with patch.object(F.urllib.request, "build_opener", return_value=Opener()):
            self.assertIsNone(F._get("https://example.invalid/x.json"))
        err.code = 500
        with patch.object(F.urllib.request, "build_opener", return_value=Opener()):
            with self.assertRaises(urllib.error.HTTPError):
                F._get("https://example.invalid/x.json")


class FeatureTests(DatabaseTest):
    def setUp(self):
        super().setUp()
        self.game(gid="g", tip=NOW + datetime.timedelta(hours=2))
        # BOS history: the regulars start all 10 games, "Foxtrot Six" comes off the bench.
        pid = 1
        for name in REGULARS + ["Foxtrot Six"]:
            self.con.execute("INSERT INTO players(player_id,name,team) VALUES(?,?,'BOS')", (pid, name))
            for i in range(10):
                self.con.execute(
                    "INSERT INTO player_game_stats(game_id,player_id,team,game_date,position,min,started,pts) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (f"h{i}", pid, "BOS", f"2026-10-{10 + i}", "G", 32.0 if name in REGULARS else 14.0,
                     1 if name in REGULARS else 0, 20.0))
            pid += 1
        self.con.execute("INSERT INTO player_season_stats(player_key,player,team,gp,avg_min,avg_pts,as_of) "
                         "VALUES('echo five','Echo Five','BOS',10,32,18,'x'),('golf seven','Golf Seven','BOS',9,22,9,'x')")
        self.con.commit()

    def store(self, data):
        F.store(self.con, DAY, F.parse(data))

    def test_missing_usual_starter_new_starter_and_confirmed_inactive(self):
        five = REGULARS[:4] + ["Foxtrot Six"]
        self.store(payload(five, "Confirmed", bos_bench=[("Echo Five", "Inactive"), ("Golf Seven", "Inactive")]))
        lu = LU.game_lineups(self.con, "g")
        bos = lu["teams"]["BOS"]
        self.assertEqual(bos["status"], "confirmed")
        self.assertEqual(bos["games"], 10)
        self.assertEqual([(m["player"], m["starts"], m["inactive"]) for m in bos["missing"]], [("Echo Five", 10, True)])
        self.assertEqual([(n["player"], n["starts"]) for n in bos["new"]], [("Foxtrot Six", 0)])
        self.assertEqual([i["player"] for i in bos["inactive"]], ["Golf Seven"])   # Echo already listed
        lal = lu["teams"]["LAL"]
        self.assertEqual((lal["status"], lal["games"], lal["missing"], lal["strength"]), ("expected", 0, [], None))
        line = LU.prompt_text(lu, "BOS", "LAL")
        self.assertIn("BOS: confirmed: Alpha One", line)
        self.assertIn("usual starters not starting: Echo Five (10/10 starts, 32 mpg, inactive)", line)
        self.assertIn("new starters: Foxtrot Six (0/10 starts)", line)
        self.assertIn("other inactive: Golf Seven (22 mpg)", line)
        self.assertIn("LAL: projected, not yet confirmed: L1 Guard", line)

    def test_usual_five_has_no_flags(self):
        self.store(payload(REGULARS))
        bos = LU.game_lineups(self.con, "g")["teams"]["BOS"]
        self.assertEqual((bos["missing"], bos["new"], bos["inactive"]), ([], [], []))

    def test_strength_is_minutes_weighted_and_needs_four_known_players(self):
        table = {"alpha one": (1.0, 30.0), "bravo two": (0.0, 10.0), "charlie three": (0.0, 30.0),
                 "delta four": (-1.0, 30.0), "foxtrot six": (2.0, 0.0)}
        self.assertAlmostEqual(LU.five_strength(["Alpha One", "Bravo Two", "Charlie Three", "Delta Four"], table), 0.0)
        self.assertAlmostEqual(LU.five_strength(["Alpha One", "Bravo Two", "Charlie Three", "Foxtrot Six"], table),
                               (30 + 2 * 1) / 71)
        self.assertIsNone(LU.five_strength(["Alpha One", "Nobody", "Charlie Three", "Delta Four"], table))
        five = REGULARS[:4] + ["Foxtrot Six"]
        self.store(payload(five))
        table["echo five"] = (3.0, 32.0)
        bos = LU.team_features(self.con, "BOS", DAY, table)
        self.assertLess(bos["strength"], bos["strength_usual"])          # lost the best regular
        self.assertIn("starting-five strength", LU.prompt_line({"teams": {"BOS": bos}}, "BOS"))

    def test_strength_from_box_scores_end_to_end(self):
        self.store(payload(REGULARS))
        bos = LU.game_lineups(self.con, "g")["teams"]["BOS"]
        self.assertIsNotNone(bos["strength"])
        self.assertAlmostEqual(bos["strength"], bos["strength_usual"])   # same five

    def test_lookahead_safe_usual_starts(self):
        self.con.execute("UPDATE player_game_stats SET game_date='2026-11-06' WHERE game_id='h9'")
        self.con.commit()
        n, _ = LU.usual_starters(self.con, "BOS", DAY)
        self.assertEqual(n, 9)                                             # the game-day row is excluded


class PromptAndFailSafeTests(DatabaseTest):
    def setUp(self):
        super().setUp()
        self.game(gid="g", tip=NOW + datetime.timedelta(hours=2))
        self.contexts.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def test_no_lineups_leaves_the_prompt_exactly_as_before(self):
        g = M.game_dict_from_db("g", self.con)
        self.assertIsNone(g["lineups"])
        before = {k: v for k, v in g.items() if k != "lineups"}
        self.assertEqual(M.build_prompt(g), M.build_prompt(before))
        self.assertNotIn("Starting lineups", M.build_prompt(g))

    def test_posted_lineups_reach_the_live_and_blind_prompts(self):
        F.store(self.con, DAY, F.parse(payload(REGULARS)))
        g = M.game_dict_from_db("g", self.con)
        self.assertIn("BOS: projected, not yet confirmed: Alpha One", g["lineups"])
        self.assertIn("Starting lineups (NBA.com", M.build_prompt(g))
        self.assertIn("Starting lineups (NBA.com", M.build_prompt(M.blind_game(g), blind=True))

    def test_feature_failure_drops_the_line_and_never_raises(self):
        F.store(self.con, DAY, F.parse(payload(REGULARS)))
        with patch.object(LU, "game_lineups", side_effect=RuntimeError("boom")):
            g = M.game_dict_from_db("g", self.con)
        self.assertIsNone(g["lineups"])
        with patch.object(LU, "strength_table", side_effect=ImportError("no pandas")):
            lu = LU.game_lineups(self.con, "g")
        self.assertIsNone(lu["teams"]["BOS"]["strength"])

    def test_source_down_is_logged_and_other_sources_still_load(self):
        with patch.object(scheduler.fetch_espn, "fetch_injuries", return_value=0) as espn, \
                patch.object(scheduler.fetch_official_injuries, "fetch", return_value=(0, "x")) as official, \
                patch.object(scheduler.INJ, "fetch_season_stats", return_value=0) as season, \
                patch.object(F, "_get", side_effect=urllib.error.URLError("down")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(F.upcoming_dates(self.con, now=NOW), [DAY])
            with patch.object(F, "upcoming_dates", return_value=[DAY]):
                scheduler.refresh_injuries(self.con)
        self.assertIn("[injuries] starting lineups FAILED: URLError", out.getvalue())
        self.assertTrue(espn.called and official.called and season.called)

    def test_sweep_predicts_with_and_without_lineups_and_snapshots_them(self):
        queued = self.contexts.enter_context(patch.object(scheduler, "queue_message"))
        self.contexts.enter_context(patch.object(scheduler, "utcnow", return_value=NOW))
        prompts = []

        def fake(game, *a, **kw):
            prompts.append(M.build_prompt(game))
            return {"GPT": GOOD}
        with patch.object(scheduler.M, "predict_all", side_effect=fake):
            scheduler.notification_pass(self.con, 3, False, False)
        self.assertNotIn("Starting lineups", prompts[-1])
        self.assertNotIn("lineups", scheduler.INJ.load_snapshot(self.con, "g"))
        self.assertEqual(queued.call_count, 1)

        self.game(gid="g2", tip=NOW + datetime.timedelta(hours=2, minutes=30))
        self.con.execute("UPDATE games SET home_team='LAL', away_team='BOS' WHERE game_id='g2'")
        F.store(self.con, DAY, F.parse(payload(REGULARS)))
        with patch.object(scheduler.M, "predict_all", side_effect=fake):
            scheduler.notification_pass(self.con, 3, False, False)
        self.assertIn("Starting lineups", prompts[-1])
        snap = scheduler.INJ.load_snapshot(self.con, "g2")
        self.assertEqual(snap["lineups"]["teams"]["BOS"]["starters"], REGULARS)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM predictions").fetchone()[0], 2)


class LineupDiffTests(DatabaseTest):
    """features.lineups.diff — what counts as a lineup change for the pre-tip re-check."""
    SEEN = {"date": DAY, "teams": {"BOS": {"status": "expected", "starters": REGULARS}, "LAL": None}}

    def cur(self, five, status="confirmed", inactive=()):
        return {"BOS": {"status": status, "starters": list(five), "inactive": list(inactive)}}

    def test_changed_confirmed_five_is_a_change(self):
        five = REGULARS[:4] + ["Foxtrot Six"]
        self.assertEqual(LU.diff(self.SEEN, self.cur(five)),
                         [{"team": "BOS", "kind": "five", "out": ["Echo Five"], "in": ["Foxtrot Six"]}])

    def test_same_five_confirmed_is_not_a_change(self):
        self.assertEqual(LU.diff(self.SEEN, self.cur(reversed(REGULARS))), [])
        # spelling differences (accents, Jr.) do not count either
        seen = {"date": DAY, "teams": {"BOS": {"starters": ["Nikola Jokić", "Jaren Jackson Jr.", *REGULARS[:3]]}}}
        self.assertEqual(LU.diff(seen, self.cur(["Nikola Jokic", "Jaren Jackson Jr", *REGULARS[:3]])), [])

    def test_projected_five_or_partial_confirmed_five_never_triggers_by_itself(self):
        five = REGULARS[:4] + ["Foxtrot Six"]
        self.assertEqual(LU.diff(self.SEEN, self.cur(five, status="expected")), [])
        self.assertEqual(LU.diff(self.SEEN, self.cur(REGULARS[:4])), [])

    def test_seen_starter_now_inactive_is_a_change(self):
        cur = self.cur(REGULARS[:4], status="expected", inactive=["Echo Five", "Golf Seven"])
        self.assertEqual(LU.diff(self.SEEN, cur),
                         [{"team": "BOS", "kind": "inactive", "out": ["Echo Five"], "in": []}])

    def test_missing_data_on_either_side_is_not_a_change(self):
        five = REGULARS[:4] + ["Foxtrot Six"]
        self.assertEqual(LU.diff(None, self.cur(five)), [])
        self.assertEqual(LU.diff({"date": DAY, "teams": {"BOS": None}}, self.cur(five)), [])
        self.assertEqual(LU.diff(self.SEEN, {"BOS": None}), [])
        self.assertEqual(LU.diff(self.SEEN, {}), [])
        self.assertEqual(LU.changes_since(self.con, "g", None), [])
        self.assertEqual(LU.changes_since(self.con, "g", self.SEEN), [])        # nothing stored now

    def test_failure_is_logged_and_means_no_change(self):
        with patch.object(LU, "tonight", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(LU.changes_since(self.con, "g", self.SEEN), [])
        self.assertIn("lineup re-check skipped: RuntimeError", out.getvalue())


class LineupRecheckTests(DatabaseTest):
    """The pre-tip re-check re-runs a game whose confirmed five differs from the one the
    models saw, exactly as it does for an injury-status change."""

    def setUp(self):
        super().setUp()
        self.contexts.enter_context(patch.object(scheduler, "utcnow", return_value=NOW))
        self.contexts.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.contexts.enter_context(patch.dict("os.environ", {"OPENROUTER_API_KEY": "k"}))
        self.queued = self.contexts.enter_context(patch.object(scheduler, "queue_message"))
        self.game(gid="g", tip=NOW + datetime.timedelta(minutes=20))

    def predicted(self, data=None):
        if data is not None:
            F.store(self.con, DAY, F.parse(data))
        with patch.object(scheduler.M, "predict_all", return_value={"GPT": GOOD}):
            scheduler.notification_pass(self.con, 3, False, False)
        self.recommendation(gid="g", pick="home", odds=1.8)
        self.queued.reset_mock()

    def recheck(self):
        prompts = []

        def fake(game, *a, **kw):
            prompts.append(M.build_prompt(game))
            return {"GPT": {**GOOD, "win_prob": 0.55}}
        with patch.object(scheduler.M, "predict_all", side_effect=fake) as rerun:
            n = scheduler.recheck_pass(self.con, False, refresh_odds=lambda: None)
            again = scheduler.recheck_pass(self.con, False, refresh_odds=lambda: None)
        self.assertEqual(again, 0)                                               # once per game
        return n, rerun.call_count, prompts

    def recs(self):
        return self.con.execute("SELECT COUNT(*) FROM recommendations").fetchone()[0]

    def rechecked(self):
        return self.con.execute("SELECT rechecked_at FROM games WHERE game_id='g'").fetchone()[0]

    def test_changed_confirmed_five_voids_reruns_once_and_alerts(self):
        self.predicted(payload(REGULARS))
        F.store(self.con, DAY, F.parse(payload(REGULARS[:4] + ["Foxtrot Six"], "Confirmed")))
        n, calls, prompts = self.recheck()
        self.assertEqual((n, calls), (1, 1))
        self.assertIn("BOS: confirmed: Alpha One", prompts[0])                  # re-run sees the confirmed five
        section, msg = self.queued.call_args[0][:2]
        self.assertEqual(section, "賽前異動")
        self.assertIn("⚠️ *先發異動*", msg)
        self.assertIn("確認先發異動：Echo Five → *Foxtrot Six*", msg)
        self.assertIn("原建議作廢：獨贏", msg)
        self.assertIn("— 依最新名單重跑 —", msg)
        stored = json.loads(self.con.execute(
            "SELECT payload FROM injury_snapshots WHERE kind='recheck'").fetchone()[0])
        self.assertEqual(stored["lineup_changes"][0]["out"], ["Echo Five"])
        self.assertEqual(stored["voided"][0]["odds"], 1.8)
        self.assertIsNotNone(self.rechecked())
        # the baseline stays what the original prediction saw
        self.assertEqual(scheduler.INJ.load_snapshot(self.con, "g")["lineups"]["teams"]["BOS"]["starters"], REGULARS)

    def test_same_five_confirmed_marks_checked_without_message_or_spend(self):
        self.predicted(payload(REGULARS))
        F.store(self.con, DAY, F.parse(payload(REGULARS, "Confirmed", bos_bench=[("Golf Seven", "Inactive")])))
        n, calls, _ = self.recheck()
        self.assertEqual((n, calls), (0, 0))
        self.queued.assert_not_called()
        self.assertEqual(self.recs(), 1)
        self.assertIsNotNone(self.rechecked())

    def test_seen_starter_now_inactive_voids_and_reruns(self):
        self.predicted(payload(REGULARS))
        F.store(self.con, DAY, F.parse(payload(REGULARS[:4], bos_bench=[("Echo Five", "Inactive")])))
        n, calls, _ = self.recheck()
        self.assertEqual((n, calls), (1, 1))
        msg = self.queued.call_args[0][1]
        self.assertIn("Echo Five：預計先發 → *缺陣*", msg)
        self.assertIn("原建議作廢：獨贏", msg)

    def test_no_lineup_seen_at_prediction_never_triggers(self):
        self.predicted()                                                         # models saw no lineup
        F.store(self.con, DAY, F.parse(payload(REGULARS[:4] + ["Foxtrot Six"], "Confirmed")))
        self.assertEqual(self.recheck()[:2], (0, 0))
        self.queued.assert_not_called()
        self.assertEqual(self.recs(), 1)
        self.assertIsNotNone(self.rechecked())

    def test_no_lineup_posted_now_never_triggers(self):
        self.predicted(payload(REGULARS))
        self.con.execute("DELETE FROM starting_lineups")                        # feed gone / not posted
        self.con.commit()
        self.assertEqual(self.recheck()[:2], (0, 0))
        self.queued.assert_not_called()
        self.assertEqual(self.recs(), 1)

    def test_lineup_failure_never_breaks_the_injury_recheck(self):
        self.predicted(payload(REGULARS))
        self.con.execute("INSERT INTO player_season_stats(player_key,player,team,gp,avg_min,avg_pts,as_of) "
                         "VALUES('jaylen brown','Jaylen Brown','BOS',8,34,25,'x')")
        self.con.execute(
            "INSERT INTO official_injuries(team,player,status,reason,matchup,game_date,report,report_label) "
            "VALUES('BOS','Jaylen Brown','Out','knee','LAL@BOS','11/06/2026','r','label')")
        self.con.commit()
        with patch.object(LU, "tonight", side_effect=RuntimeError("boom")):
            n, calls, _ = self.recheck()
        self.assertEqual((n, calls), (1, 1))                                     # injury path still works
        head = self.queued.call_args[0][1].split("\n")[0]
        self.assertIn("⚠️ *傷兵異動*", head)
        self.assertEqual(self.recs(), 0)
