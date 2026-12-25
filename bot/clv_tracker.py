# -*- coding: utf-8 -*-
"""
Closing Line Value (CLV) Tracker (v2.1):
- Instant 0-credit exit (<0.1s) when there are no active PENDING picks without close_odds.
- Uses unified throttled `odds_snapshot.odds_api_get` with `allow_reserve=True` so open bets
  always get their closing line even when the 30-credit sacred reserve is active.
"""
import logging
import os
from datetime import datetime, timezone

import odds_snapshot
from config import CLV_WINDOW_MIN_AFTER, CLV_WINDOW_MIN_BEFORE, HOCKEY_INCL_OT_KEYS, ODDS_REGION, ODDS_THROTTLE_SEC

log = logging.getLogger("clv")
EVENT_ODDS_URL = "https://api.the-odds-api.com/v4/sports/{sport_key}/events/{event_id}/odds"


def compute_clv_pct(odds_open: float, odds_close: float) -> float:
    if not odds_open or not odds_close or odds_close <= 1.0:
        return 0.0
    return round(((float(odds_open) / float(odds_close)) - 1.0) * 100.0, 2)


def _market_key_for_pick(pick: dict) -> str:
    if pick.get("market_key"):
        return pick["market_key"]
    mt = (pick.get("market_type") or "").lower()
    if "инд" in mt:
        return "team_totals"
    if "обе" in mt or "оз" in mt:
        return "btts"
    if "фор" in mt:
        return "spreads"
    if "двойн" in mt:
        return "double_chance"
    if "исход" in mt:
        return "h2h"
    return "totals"


def capture_closing_lines(site_data: dict, force_now: bool = False, dry_run: bool = False) -> int:
    """
    Checks PENDING picks without close_odds.
    Exits immediately (0 API calls) if there are no PENDING picks in pre-kickoff window.
    """
    pending = [
        p for p in site_data.get("picks", [])
        if p.get("status") == "PENDING" and not p.get("needs_review")
    ]
    if not pending:
        log.info("CLV fast-exit: 0 PENDING picks in docs/data.json (0 API calls).")
        return 0

    now_utc = datetime.now(timezone.utc)
    due = []
    for p in pending:
        if p.get("close_odds") is not None or p.get("odds_close") is not None:
            continue
        commence_raw = p.get("commence_time") or p.get("commence_utc")
        if not commence_raw or not p.get("event_id") or not p.get("sport_key"):
            continue
        start_utc = datetime.fromisoformat(commence_raw.replace("Z", "+00:00")).astimezone(timezone.utc)
        mins_to_start = (start_utc - now_utc).total_seconds() / 60.0
        if force_now or (-CLV_WINDOW_MIN_AFTER <= mins_to_start <= CLV_WINDOW_MIN_BEFORE):
            due.append(p)

    if not due:
        log.info("CLV check: 0 picks in pre-kickoff window (0 API credits spent).")
        return 0

    budget = odds_snapshot._load_budget()
    updated = 0
    for p in due:
        mkey = _market_key_for_pick(p)
        if not odds_snapshot.can_spend(1, budget, allow_reserve=True):
            log.warning("CLV check paused: credits exhausted (%s).", budget.get("credits_remaining"))
            break

        resp, _, hit_ooc = odds_snapshot.odds_api_get(
            EVENT_ODDS_URL.format(sport_key=p["sport_key"], event_id=p["event_id"]),
            params={
                "apiKey": os.environ["ODDS_API_KEY"],
                "regions": ODDS_REGION,
                "markets": mkey,
                "oddsFormat": "decimal",
            },
            timeout=15,
            throttle_sec=ODDS_THROTTLE_SEC,
            budget=budget,
            dry_run=dry_run,
        )
        if hit_ooc:
            break
        if resp is None or resp.status_code != 200:
            continue

        try:
            data = resp.json()
        except ValueError:
            continue

        is_hockey = p.get("sport") == "Хоккей"
        is_na_hockey = is_hockey and p.get("sport_key") in HOCKEY_INCL_OT_KEYS
        is_euro_hockey = is_hockey and not is_na_hockey

        groups = odds_snapshot._extract_market_groups(
            data.get("bookmakers", []), p.get("home_en", ""), p.get("away_en", ""),
            is_hockey_incl_ot=is_na_hockey,
            is_euro_hockey=is_euro_hockey,
        )
        target_label = p.get("market", "")
        close_val = None
        for grp in groups.values():
            pin = grp.get("pinnacle") or {}
            med = grp.get("soft_median") or {}
            if target_label in pin:
                close_val = round(float(pin[target_label]), 2)
                break
            if target_label in med:
                close_val = round(float(med[target_label]), 2)
                break

        if close_val and close_val > 1.01:
            open_val = float(p.get("open_odds") or p.get("odds_open") or p.get("odds") or close_val)
            clv = compute_clv_pct(open_val, close_val)
            p["open_odds"] = round(open_val, 2)
            p["odds_open"] = round(open_val, 2)
            p["close_odds"] = close_val
            p["odds_close"] = close_val
            p["clv_pct"] = clv
            p["clv_captured_at"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
            updated += 1
            log.info(
                "Captured CLV for %s (%s): open=%.2f -> close=%.2f (CLV %+.2f%%)",
                p["match"], target_label, open_val, close_val, clv,
            )

    return updated
