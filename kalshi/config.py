"""Kalshi settings, all from environment variables (the scheduler loads ~/nba-betting/.env).

  KALSHI_MODE            off | dry_run | live              (default off)
  KALSHI_LIVE_CONFIRM    must be exactly "yes" for live orders
  KALSHI_ENV             prod | demo                       (default prod)
  KALSHI_BASE_URL        overrides the base URL for KALSHI_ENV
  KALSHI_MIN_P           card skips when P <= this         (default 55, the card rule)
  KALSHI_MIN_AGREE       card skips when fewer models agree (default 6, the card rule)
  KALSHI_TIERS           "offset:stake,..." ask-vs-P brackets, cheapest first
                         (default "-5:20,0:10,5:5": A<=P-5 -> $20, <=P -> $10, <=P+5 -> $5)
  KALSHI_DAILY_CAP_USD   optional max total cost per NBA (ET) date; empty = no cap
  KALSHI_NOTIFY          1 = queue a 繁中 summary to the NBA group's pending dir (default 1)
  KALSHI_MIN_LEAD_S      do not place an order this close to tip-off (default 60 s)
"""
import os
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

PROD_URL = "https://external-api.kalshi.com/trade-api/v2"
DEMO_URL = "https://external-api.demo.kalshi.co/trade-api/v2"
MODES = ("off", "dry_run", "live")
DEFAULT_TIERS = ((-5, 20.0), (0, 10.0), (5, 5.0))


def _tiers(raw: Optional[str]) -> Tuple[Tuple[int, float], ...]:
    if not raw or not raw.strip():
        return DEFAULT_TIERS
    out = []
    for part in raw.split(","):
        off, stake = part.split(":")
        out.append((int(off), float(stake)))
    out.sort(key=lambda t: t[0])
    return tuple(out)


@dataclass
class Config:
    mode: str = "off"
    live_confirm: bool = False
    base_url: str = PROD_URL
    min_p: int = 55
    min_agree: int = 6
    tiers: Tuple[Tuple[int, float], ...] = DEFAULT_TIERS
    daily_cap_usd: Optional[float] = None
    notify: bool = True
    min_lead_s: int = 60

    @classmethod
    def from_env(cls, env=None) -> "Config":
        e = os.environ if env is None else env
        mode = (e.get("KALSHI_MODE") or "off").strip().lower()
        if mode not in MODES:
            mode = "off"   # an unknown value never turns trading on
        kenv = (e.get("KALSHI_ENV") or "prod").strip().lower()
        base = (e.get("KALSHI_BASE_URL") or "").strip() or (DEMO_URL if kenv == "demo" else PROD_URL)
        cap = (e.get("KALSHI_DAILY_CAP_USD") or "").strip()
        return cls(
            mode=mode,
            live_confirm=(e.get("KALSHI_LIVE_CONFIRM") or "").strip() == "yes",
            base_url=base.rstrip("/"),
            min_p=int(e.get("KALSHI_MIN_P") or 55),
            min_agree=int(e.get("KALSHI_MIN_AGREE") or 6),
            tiers=_tiers(e.get("KALSHI_TIERS")),
            daily_cap_usd=float(cap) if cap and cap.lower() != "none" else None,
            notify=(e.get("KALSHI_NOTIFY") or "1").strip().lower() not in ("0", "false", "off", "no"),
            min_lead_s=int(e.get("KALSHI_MIN_LEAD_S") or 60),
        )
