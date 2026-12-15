# -*- coding: utf-8 -*-
"""
Closing Line Value (CLV) Tracker (Requirement #2):
Captures closing odds 5-10 minutes before kickoff (window [kickoff - 35m, kickoff + 2m] to handle GitHub cron jitter)
with MAXIMUM API economy:
  - 0 credits when no PENDING pick is inside the pre-kickoff window.
  - Batches picks by sport_key with eventIds=... & regions=eu & markets=totals (1 single credit!).
"""
import logging
import os
import statistics
from datetime import datetime, timezone

import requests

from config import CLV_CREDIT_FLOOR, CLV_WINDOW_MIN_AFTER, CLV_WINDOW_MIN_BEFORE, LEAGUES, MIN_BOOKMAKERS, ODDS_REGION

log = logging.getLogger("clv")
SPORTS_URL = "https://api.the-odds-api.com/v4/sports/"
ODDS_URL = "https://api.the-odds-api.com/v4/sports/{sport_key}/odds"


def compute_clv_pct(odds_open: float, odds_close: float) -> float:
    """
    Standard decimal CLV %: ((odds_open / odds_close) - 1) * 100.
    Example: opened 1.86, closed 1.74 -> +6.90% (we beat the closing line!).
    """
    if not odds_open or not odds_close or odds_close <= 1.0:
        return 0.0
    return round(((float(odds_open) / float(odds_close)) - 1.0) * 100.0, 2)


def _credits_left() -> int:
    try:
        r = requests.get(SPORTS_URL, params={"apiKey": os.environ["ODDS_API_KEY"]}, timeout=12)
        val = r.headers.get("x-requests-remaining")
        return int(float(val)) if val is not None else 500
    except (requests.RequestException, ValueError):
        return 500


def _sport_key_for_pick(pick: dict) -> str:
    if pick.get("sport_key"):
        return pick["sport_key"]
    for lg in LEAGUES:
        if lg[2] == pick.get("espn_path") or lg[1] == pick.get("league"):
            return lg[3]
    return ""


def capture_closing_lines(site_data: dict, force_now: bool = False) -> int:
    """
    Checks PENDING picks without odds_close.
    Only calls The Odds API if at least one pick starts within [now - 2m, now + 35m] (or force_now=True).
    Returns number of picks updated with closing odds.
    """
    now_utc = datetime.now(timezone.utc)
    due_by_sport = {}

    for p in site_data.get("picks", []):
        if p.get("status") != "PENDING" or p.get("odds_close") is not None:
            continue
        if not p.get("commence_utc") or not p.get("event_id"):
            continue
        start_utc = datetime.fromisoformat(p["commence_utc"].replace("Z", "+00:00")).astimezone(timezone.utc)
        mins_to_start = (start_utc - now_utc).total_seconds() / 60.0
        if force_now or (-CLV_WINDOW_MIN_AFTER <= mins_to_start <= CLV_WINDOW_MIN_BEFORE):
            sp_key = _sport_key_for_pick(p)
            if sp_key:
                due_by_sport.setdefault(sp_key, []).append(p)

    if not due_by_sport:
        log.info("CLV check: 0 picks in pre-kickoff window (0 API credits spent).")
        return 0

    rem = _credits_left()
    if rem < CLV_CREDIT_FLOOR:
        log.warning("CLV check skipped to preserve low Odds API credit reserve (%d left).", rem)
        return 0

    updated = 0
    for sp_key, picks_group in due_by_sport.items():
        event_ids = ",".join(sorted({p["event_id"] for p in picks_group}))
        try:
            resp = requests.get(
                ODDS_URL.format(sport_key=sp_key),
                params={
                    "apiKey": os.environ["ODDS_API_KEY"],
                    "regions": ODDS_REGION,
                    "markets": "totals",
                    "oddsFormat": "decimal",
                    "eventIds": event_ids,
                },
                timeout=15,
            )
            if resp.status_code != 200:
                log.warning("CLV fetch %s returned HTTP %s", sp_key, resp.status_code)
                continue
            events_map = {ev.get("id"): ev for ev in resp.json()}
        except (requests.RequestException, ValueError) as exc:
            log.warning("CLV fetch failed for %s: %s", sp_key, exc)
            continue

        for p in picks_group:
            ev = events_map.get(p["event_id"])
            if not ev:
                continue
            prices = []
            for bm in ev.get("bookmakers", []):
                for mk in bm.get("markets", []):
                    if mk.get("key") == "totals":
                        for oc in mk.get("outcomes", []):
                            lbl = f"{'ТБ' if oc.get('name') == 'Over' else 'ТМ'} ({oc.get('point')})"
                            if lbl == p.get("market"):
                                prices.append(float(oc.get("price", 0)))
            if len(prices) >= max(1, MIN_BOOKMAKERS - 1):
                close_val = round(statistics.median(prices), 2)
                open_val = float(p.get("odds_open") or p.get("odds") or close_val)
                p["odds_open"] = round(open_val, 2)
                p["odds_close"] = close_val
                p["clv_pct"] = compute_clv_pct(open_val, close_val)
                p["clv_captured_at"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
                updated += 1
                log.info("Captured CLV for %s (%s): open=%.2f -> close=%.2f (CLV %+.2f%%)",
                         p["match"], p["market"], open_val, close_val, p["clv_pct"])

    return updated
