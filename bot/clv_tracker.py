# -*- coding: utf-8 -*-
"""
Closing Line Value (CLV) Tracker:
Captures pre-kickoff closing odds across ALL supported markets (totals, spreads, h2h, btts, team_totals, double_chance)
within the strict daily credit budget (0 credits outside pre-kickoff window).
"""
import logging
import os
from datetime import datetime, timezone

import requests

import odds_snapshot
from config import CLV_WINDOW_MIN_AFTER, CLV_WINDOW_MIN_BEFORE, ODDS_REGION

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
    Only calls The Odds API when a pick starts within [now - 2m, now + 35m] (or force_now=True).
    """
    now_utc = datetime.now(timezone.utc)
    due = []
    for p in site_data.get("picks", []):
        if p.get("status") != "PENDING":
            continue
        if p.get("close_odds") is not None or p.get("odds_close") is not None:
            continue
        if not p.get("commence_utc") or not p.get("event_id") or not p.get("sport_key"):
            continue
        start_utc = datetime.fromisoformat(p["commence_utc"].replace("Z", "+00:00")).astimezone(timezone.utc)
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
        if not odds_snapshot.can_spend(1, budget):
            log.warning("CLV check paused: daily credit budget reached (%d).", budget["spent_today"])
            break
        try:
            resp = requests.get(
                EVENT_ODDS_URL.format(sport_key=p["sport_key"], event_id=p["event_id"]),
                params={
                    "apiKey": os.environ["ODDS_API_KEY"],
                    "regions": ODDS_REGION,
                    "markets": mkey,
                    "oddsFormat": "decimal",
                },
                timeout=15,
            )
        except requests.RequestException as exc:
            log.warning("CLV request failed for %s: %s", p["match"], exc)
            continue

        odds_snapshot.record_spend(budget, 1, resp.headers, dry_run=dry_run)
        if resp.status_code != 200:
            continue

        data = resp.json()
        groups = odds_snapshot._extract_market_groups(
            data.get("bookmakers", []), p.get("home_en", ""), p.get("away_en", "")
        )
        target_label = p.get("market", "")
        close_val = None
        for grp in groups.values():
            # Prefer Pinnacle closing line if available, else EU market median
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
            log.info("Captured CLV for %s (%s): open=%.2f -> close=%.2f (CLV %+.2f%%)",
                     p["match"], target_label, open_val, close_val, clv)

    return updated
