-- NBA betting predictor — schema v3 (ADDITIVE, 2026-11-05): live-season scheduler.
-- Applied by db/migrate.py after v1 + v2. Column additions live in migrate.ADD_COLUMNS.
-- SAFE TO RE-RUN. Never drops.

-- ESPN standings snapshot, one row per team (refreshed every sweep; cheap, free).
CREATE TABLE IF NOT EXISTS team_form (
  team TEXT PRIMARY KEY,                 -- nba_api abbreviation (GSW, NOP, ...)
  team_name TEXT, conference TEXT,
  wins INTEGER, losses INTEGER, win_pct REAL,
  home_record TEXT, road_record TEXT, last10 TEXT, streak TEXT,
  avg_pts_for REAL, avg_pts_against REAL, point_diff REAL,
  playoff_seed INTEGER,
  as_of TEXT
);

-- ESPN injury report, cleared + reloaded every sweep (a healed player must disappear).
CREATE TABLE IF NOT EXISTS team_injuries (
  team TEXT, player TEXT, status TEXT, comment TEXT, as_of TEXT,
  PRIMARY KEY (team, player)
);

-- Daily snapshot of model_record so the site can draw the wallet curve.
CREATE TABLE IF NOT EXISTS model_wallet_history (
  as_of_date TEXT, model TEXT, bets INTEGER, wins INTEGER, pnl REAL,
  PRIMARY KEY (as_of_date, model)
);

-- 2026-11-06: official NBA injury report (15-minute PDF), cleared + reloaded each run.
-- game_date is the PDF's MM/DD/YYYY; status includes Probable/Questionable/Doubtful/
-- Available and 'NOT YET SUBMITTED' (player = '').
CREATE TABLE IF NOT EXISTS official_injuries (
  team TEXT, player TEXT, status TEXT, reason TEXT, matchup TEXT, game_date TEXT,
  report TEXT, report_label TEXT,
  PRIMARY KEY (team, player, game_date)
);

-- ESPN season averages per player (role weight for injury impact), reloaded each run.
CREATE TABLE IF NOT EXISTS player_season_stats (
  player_key TEXT, player TEXT, team TEXT, gp REAL, avg_min REAL, avg_pts REAL, as_of TEXT,
  PRIMARY KEY (player_key, team)
);

-- What the injury picture looked like when a game was predicted ('predict') and at the
-- pre-tip re-check ('recheck'; payload also archives any voided recommendations).
CREATE TABLE IF NOT EXISTS injury_snapshots (
  game_id TEXT, kind TEXT, taken_at TEXT, payload TEXT,
  PRIMARY KEY (game_id, kind)
);

-- 2026-12-06: "blind" experiment. The same 7 models, run in parallel with every live
-- prediction on a prompt WITHOUT any market information (models/predict.py blind_game).
-- Kept in its own table on purpose: nothing that builds the live consensus, the
-- recommendations, the wallets, the WhatsApp messages or the site reads it, so the
-- experiment cannot leak into live output. scripts/compare_blind.py reads it.
-- win_prob = HOME win probability (same convention as predictions.win_prob).
-- market_home_prob = vig-free home probability of the odds used for the live run, so
-- the comparison uses the market price at prediction time. home_won: 1/0, NULL on a tie.
CREATE TABLE IF NOT EXISTS blind_predictions (
  game_id TEXT, model TEXT, market TEXT DEFAULT 'moneyline',
  pick TEXT, win_prob REAL, pred_margin REAL, pred_total REAL, confidence TEXT,
  reasoning TEXT, market_home_prob REAL, created_at TEXT,
  home_won INTEGER, settled_at TEXT,
  PRIMARY KEY (game_id, model, market)
);

-- 2026-12-12: starting lineups from NBA.com's daily lineups JSON (data/fetch_lineups.py).
-- One row per listed player; the rows of an ET date are replaced on every fetch, older
-- dates are kept. starter=1: in the starting five. lineup_status: Expected (projected) /
-- Confirmed (official, ~30 min before tip; then the whole roster is listed with
-- roster_status Active / Inactive). player_key = data.injuries.norm_name(player).
CREATE TABLE IF NOT EXISTS starting_lineups (
  game_date TEXT, team TEXT, player_key TEXT, player TEXT, person_id INTEGER,
  nba_game_id TEXT, opponent TEXT, is_home INTEGER, position TEXT, starter INTEGER,
  lineup_status TEXT, roster_status TEXT, updated TEXT, as_of TEXT,
  PRIMARY KEY (game_date, team, player)
);
