# NBA Betting Predictor

Multi-LLM (via OpenRouter) NBA game-prediction + edge-vs-line system, live for the
2026-27 season since 2026-11-05. Same shape as the sibling `football-betting` (World Cup)
and `mlb-betting` projects: free data layer -> multi-model consensus -> edge engine ->
settlement at real prices -> WhatsApp + public site. See `PLAN.md` for the original
architecture and `scripts/run_scheduler.py` for what actually runs.

**Status: paper-trading. No edge demonstrated yet.** The MLB sibling was stopped on
2026-09-01 after 332 graded recommendations at -12% ROI, and its wallets had been
inflated by grading every pick at a flat 1.91 — this repo grades at a captured quoted
price (see `engine/settle.py`). Read the wallet curve on the site before believing
anything.

## What runs (cron on the mini, America/Phoenix — Rich's timezone too)

```
09-19 every 2h  sweep   ESPN schedule/standings/injuries/news -> the-odds-api (h2h+spreads,
                        representative quotes, in-play prices skipped) -> 7 LLMs in parallel ->
                        consensus -> edge -> ONE message per sweep: the bets first, the first
                        tip-off as the deadline, then per-game detail. 3h window, so each game
                        is predicted 1-3h before tip-off.
23:45, 07:00    settle  ESPN results -> grade every model pick + recommendation at the price
                        captured when it was made -> wallets -> 賽果 message
08:00           digest  today's slate (Arizona time) with the current favourite + spread
08-20 :05/:20/  recheck 3-25 min before each predicted tip: official NBA injury report + ESPN
  :35/:50               vs the snapshot the models saw. A rotation player's status change
                        (>= 8 expected minutes) voids the picks, re-runs the models at fresh
                        odds and sends one ⚠️ 傷兵異動 message. A confirmed NBA.com starting
                        five that differs from the one the models saw (or a seen starter now
                        Inactive) does the same (⚠️ 先發異動). No change = no message, no spend.
each run      scripts/deploy_site.sh rebuilds docs/data/site.json and pushes (GitHub Pages)
```

The scheduler never sends WhatsApp itself: it atomically publishes complete sections to
`~/.whatsapp-channel/pending/nba-sweep-*.md` and the Kai agent forwards. Idempotent via
`games.notified_at / settled_notified_at / digest_at`.
Failed or disabled model runs leave games eligible for the next sweep; they do not
publish a no-bet conclusion or mark the game as notified.

## Layers

```
data/      fetch_espn.py   schedule + results + standings + injuries (free, no key, reliable)
           fetch_official_injuries.py  the league's 15-minute injury PDF (Probable /
                           Questionable / Doubtful / Out), parsed with the standard library
           fetch_lineups.py  NBA.com daily lineups JSON (stats.nba.com/js/data/leaders/
                           00_daily_lineups_YYYYMMDD.json, a static file, no key): projected
                           ("Expected") fives before tip (whole 12/12 evening slate up by 17:10
                           ET; first-posting time not yet measured), "Confirmed" fives + Active/
                           Inactive roster ~30 min before tip; refreshed every sweep/re-check
           injuries.py     one injury view per game (official first, ESPN fallback) with ESPN
                           season minutes as role weight; snapshots + diff for the re-check
           fetch_odds.py   all books stored; most common line + observed lower median price
           teams.py        one naming map for nba_api / ESPN / odds-api; canonical game id
                           = "<ET date>_<AWAY>@<HOME>" so no source needs reconciling
           fetch_players.py / fetch_results.py   optional nba_api layer (stats.nba.com is
                           often unreachable; the scheduler does not depend on it)
features/  lineups.py      tonight's five vs the usual starters (last 10 games, ESPN box
                           `started`): usual starters missing, new starters, confirmed-
                           inactive rotation players, minutes-weighted same-position strength
                           of tonight's five vs the usual five. One line in the shared prompt
                           (live and blind) only when a lineup is posted; any failure = no line
features/ analysis/        player-level modules (only run when nba_api data exists;
                           injuries_rest_b2b runs live without it on data/injuries.py)
           fetch_news.py   ESPN news feed (league + per-team), last-72h headlines go into the prompt
models/    predict.py      ONE shared prompt -> gpt-5.6-sol / claude-opus-5.6 / gemini-3.1-pro /
                           deepseek-v4-pro-0813 / kimi-k2.6 / grok-4.7 / glm-5.3-prime (OpenRouter)
engine/    edge.py         consensus + EV; moneyline only on the models' side, probability
                           = average of model consensus and vig-free market, EV +5%..+15%
                           (above = model error, whole game skipped), 66% agreement;
                           spread needs a 3-pt buffer (not on the moneyline side), total 6
           settle.py       real-price grading, Brier-gated model weights, wallet history,
                           blind-experiment outcomes
scripts/   run_scheduler.py  the loop; cron-nba.sh wrapper; deploy_site.sh
pipeline/  build_site_json.py -> docs/data/site.json
docs/      static site (GitHub Pages, source = main /docs)
frontend/  old FastAPI dashboard (loopback), still works
```

## Setup

```bash
pip install -r requirements.txt           # nba_api pandas fastapi uvicorn python-dotenv requests
cp .env.example .env                      # OPENROUTER_API_KEY, ODDS_API_KEY
python3 db/migrate.py                     # additive, idempotent (v1 + v2 + v3)
```

## Run

```bash
python3 scripts/run_scheduler.py --dry-run --skip-models   # data + odds + settlement preview; no pre-game alerts
python3 scripts/run_scheduler.py --dry-run --limit 1       # one real 6-model prediction
python3 scripts/run_scheduler.py                           # what cron runs
NBA_SKIP_ODDS=1 python3 scripts/run_scheduler.py --skip-models --hours-ahead 0   # settle only
python3 scripts/run_scheduler.py --digest                  # tomorrow's schedule
python3 scripts/run_scheduler.py --recheck --dry-run       # pre-tip injury re-check preview
python3 pipeline/build_site_json.py                        # rebuild the site data
```

Each layer runs standalone too: `python3 data/fetch_espn.py`, `python3 data/fetch_odds.py`,
`python3 engine/settle.py`, `python3 engine/edge.py` (self-test), `python3 models/predict.py`
(prints the shared prompt, no key needed).

## Regression checks

```bash
python3 -m unittest discover -v
```

Tests use in-memory SQLite and isolated pending directories, without network calls,
API keys, model spend, or WhatsApp delivery. They cover settlement, retry after model
failure, complete pending-file publication, scheduled tip coverage, quoted line/price
pairs, and lifetime recommendation totals. Result cards show the last 14 days; summary
counts and P&L include all settled recommendations with a valid captured price.

## Budget

the-odds-api free tier = 500 credits/month. Each odds call is 2 credits (h2h+spreads;
totals dropped) and only runs when a game is inside the window, so a normal day is ~8
credits, a weekend ~12 (~250-300/month). OpenRouter: 7 calls per game, measured $0.085
per game on 2026-11-05 (opus-5.5 / gpt-5.6 reasoning tokens), ~12 games/day in season,
so roughly $30/month.

**Blind experiment (2026-12-06, default on): doubles the OpenRouter calls** (~$0.17/game,
~$60/month). Every live model run also runs the same 7 models on the prompt minus all
market information; results go to `blind_predictions` only (never the consensus, recs,
wallets, messages or site). `python3 scripts/compare_blind.py` compares blind consensus,
live consensus and the vig-free market by Brier. Turn it off with `NBA_BLIND_RUN=0`
(e.g. `export NBA_BLIND_RUN=0` in the cron wrapper or `.env`) after 2-3 weeks.

## Kalshi auto-bet + history sync (2026-12-21)

`kalshi/` places Rich's moneyline bets on Kalshi from the same card the NBA group gets,
and pulls his Kalshi history for reconciliation. API: Kalshi Trade API v2, OpenAPI spec
v3.41.0 (`https://docs.kalshi.com/openapi.yaml`). **Off by default.**

Auto-bet (`kalshi/autobet.py`, hooked into `run_scheduler.py`, no crontab change):
- Card = consensus winner + P (rounded %); skip when P <= 55 or fewer than 6 models agree.
- Best YES ask A of the winner's `KXNBAGAME-<YYMONDD><AWAY><HOME>-<TEAM>` market picks the
  stake: A <= P-5 -> $20, <= P -> $10, <= P+5 -> $5, above -> no bet (`KALSHI_TIERS`).
- One limit BUY YES per game at the tier's ceiling price, count = floor(stake / price),
  expiring at the scheduled tip-off, `client_order_id = nba-auto-<date>-<AWAY>-<HOME>`.
  No parlays, spreads or in-game adds; a game is never bet twice (`auto_bets` table).
- After a pre-tip re-run (injury / starting-lineup change) a flipped, skipped, failed or
  re-priced card cancels the still-resting order (filled contracts are kept).
- Summary lines go to `~/.whatsapp-channel/pending/nba-kalshi-*.md` (task `nba-kalshi`).

| setting | default | meaning |
|---|---|---|
| `KALSHI_MODE` | `off` | `off` / `dry_run` (log only, never calls the order endpoint) / `live` |
| `KALSHI_LIVE_CONFIRM` | — | must be `yes` for live orders |
| `KALSHI_ENV` | `prod` | `demo` = `external-api.demo.kalshi.co` |
| `KALSHI_TIERS` | `-5:20,0:10,5:5` | `offset:stake` brackets of A vs P |
| `KALSHI_MIN_P` / `KALSHI_MIN_AGREE` | `55` / `6` | card skip rules |
| `KALSHI_DAILY_CAP_USD` | none | optional max cost per NBA date |
| `KALSHI_NOTIFY` | `1` | queue the 繁中 summary |

Credentials come from `~/.config/agent-secrets/kalshi-api-key-id` and `kalshi-api-private-key`
(chmod 600) of the user that runs cron on the mini, with the macOS Keychain as fallback: background
sessions on the mini cannot read the login Keychain.
Generate the key pair on the mini, then create the API key on kalshi.com by pasting the public key,
so the private key never leaves the machine. Give it only `read` and `write::trade` (no transfers).

```bash
umask 077; cd ~/.config/agent-secrets
/opt/homebrew/bin/openssl genpkey -algorithm ed25519 -out kalshi-api-private-key
/opt/homebrew/bin/openssl pkey -in kalshi-api-private-key -pubout     # paste this on kalshi.com
echo '<KEY_ID>' > kalshi-api-key-id
cd ~/nba-betting && /usr/bin/python3 -m kalshi.autobet check          # signed balance read
```

Kalshi's API location verification expires after 7 days; renew it on the Account & security page.

Turn it on (the scheduler loads `.env`): `KALSHI_MODE=dry_run` to watch, or
`KALSHI_MODE=live` plus `KALSHI_LIVE_CONFIRM=yes` to trade; `KALSHI_MODE=off` stops it.
`python3 -m kalshi.autobet status --date 2026-12-22` lists what it did.

History (`kalshi/history.py`, read-only GETs): fills (live + archive), settlements and
archived positions since a date, NBA markets only (KXNBA* and parlays with an NBA leg), to
`data/kalshi_history/<date>/` (git-ignored): `fills.csv`, `positions.csv`,
`daily_summary.csv`, `excluded.csv`, `ledger_diff.md/.csv` (vs `rich-wallet.md`).

```bash
python3 -m kalshi.history --since 2026-11-01 --save-json /tmp/kalshi-raw.json
python3 -m kalshi.history --from-json /tmp/kalshi-raw.json      # offline re-run
```

## Known limitations

- Spread/total recommendations have no probability behind them, only a buffer vs the
  consensus number; moneyline is the only market with a real EV.
- Model weights stay uniform unless a model's per-game Brier differs significantly from the
  cross-model mean (paired t, >=100 common settled games, |t|>=1.96); then 1-0.1t, capped
  to [0.5, 1.5]. Wallet P&L and hit rate no longer set weights (2026-12-06).
- Closing-line value (`recommendations.close_odds`) has a column but no capture job yet.
- Analysis modules (player-level) only contribute when stats.nba.com is reachable.
