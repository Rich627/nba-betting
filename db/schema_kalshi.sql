-- 2026-12-21: Kalshi auto-bet log (kalshi/autobet.py). ADDITIVE, SAFE TO RE-RUN. Never drops.
-- One row per (game, mode): at most one auto-bet per game. dry_run rows are written exactly
-- like live rows but never reach the order endpoint. `status`:
--   skipped     card said skip, the ask was above the top tier, the cap was hit, or the
--               card was first seen after its order window (60-30 min before tip) closed
--   deferred    card kept on the row until its order window opens (2026-12-24); no order yet
--   dry_run     what a live run would have ordered (no order sent)
--   submitting  live row written BEFORE the create-order call (crash-safe idempotency)
--   placed      Kalshi accepted the order (order_id set)
--   unknown     create-order timed out / 5xx: may or may not exist; never resubmitted blindly
--   blocked     live mode without KALSHI_LIVE_CONFIRM=yes or without stored credentials
--   canceled    the card flipped/withdrew before tip and the resting remainder was canceled
--   error       anything else (message in `reason`)
CREATE TABLE IF NOT EXISTS auto_bets (
  game_id TEXT NOT NULL,
  mode TEXT NOT NULL,                 -- dry_run | live
  et_date TEXT,                       -- NBA (US/Eastern) game date, for the optional daily cap
  team TEXT,                          -- card winner (nba_api abbreviation)
  p INTEGER,                          -- card probability P in %
  agree_n INTEGER, n_models INTEGER,
  ask_cents INTEGER,                  -- best YES ask when evaluated
  tier INTEGER,                       -- 1 = A <= P-5, 2 = P-5 < A <= P, 3 = P < A <= P+5
  stake_usd REAL,                     -- tier stake (budget)
  limit_cents INTEGER,                -- limit price = the tier's ceiling
  count INTEGER,                      -- floor(stake / limit price)
  cost_usd REAL,                      -- count * limit price (max spend, before fees)
  ticker TEXT, client_order_id TEXT, order_id TEXT,
  fill_count REAL, remaining_count REAL,
  status TEXT NOT NULL,
  reason TEXT,
  tip_utc TEXT,
  created_at TEXT, updated_at TEXT,
  PRIMARY KEY (game_id, mode)
);
