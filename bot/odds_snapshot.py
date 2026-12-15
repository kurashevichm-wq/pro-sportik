# -*- coding: utf-8 -*-
"""The Odds API in economy mode + local daily snapshots (re-used later, 0 extra credits)."""
import json
import logging
import os
import statistics
from datetime import datetime, timedelta, timezone

import requests

import espn
from config import (
    LEAGUES, LOOKAHEAD_HOURS, LOW_CREDIT_FLOOR, MAX_LEAGUES_PER_DAY, MIN_BOOKMAKERS, MSK, ODDS_MARKETS_ECONOMY,
    ODDS_MARKETS_FULL, ODDS_REGION, SNAP_DIR, SNAPSHOT_KEEP_DAYS,
)

log = logging.getLogger("odds")
ODDS_URL = "https://api.the-odds-api.com/v4/sports/{key}/odds"
SPORTS_URL = "https://api.the-odds-api.com/v4/sports/"


def snapshot_path(day_msk: str):
    return SNAP_DIR / f"{day_msk}.json"


def load_snapshot(day_msk: str):
    path = snapshot_path(day_msk)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def recent_snapshots(days: int = 3) -> list:
    today = datetime.now(MSK).date()
    out = []
    for delta in range(days):
        snap = load_snapshot((today - timedelta(days=delta)).isoformat())
        if snap:
            out.append(snap)
    return out


def _credits_remaining():
    """/v4/sports costs 0 credits and returns the quota headers."""
    try:
        resp = requests.get(SPORTS_URL, params={"apiKey": os.environ["ODDS_API_KEY"]}, timeout=15)
        value = resp.headers.get("x-requests-remaining")
        return int(float(value)) if value is not None else None
    except (requests.RequestException, ValueError):
        return None


def _active_leagues(now_utc: datetime) -> list:
    """Free ESPN check: which leagues really have games in the next LOOKAHEAD_HOURS."""
    active = []
    for league in LEAGUES:
        events = espn.events_around(league[2], now_utc, days_back=0, days_fwd=1)
        upcoming = [e for e in events if 0.5 <= (e["start_utc"] - now_utc).total_seconds() / 3600 <= LOOKAHEAD_HOURS]
        if upcoming:
            active.append((league, len(upcoming)))
    hockey = [a for a in active if a[0][0] == "Хоккей"]
    football = sorted([a for a in active if a[0][0] == "Футбол"], key=lambda a: -a[1])
    chosen = hockey[:1] + football
    return [a[0] for a in chosen[:MAX_LEAGUES_PER_DAY]]


def _median(values):
    return round(statistics.median(values), 2) if values else None


def _parse_event(raw: dict, league: tuple) -> dict:
    home, away = raw.get("home_team", ""), raw.get("away_team", "")
    h2h_prices = {"home": [], "draw": [], "away": []}
    totals_prices = {}
    bookmakers = raw.get("bookmakers", [])
    for bm in bookmakers:
        for market in bm.get("markets", []):
            if market.get("key") == "h2h":
                for oc in market.get("outcomes", []):
                    name, price = oc.get("name"), float(oc.get("price", 0))
                    if name == home:
                        h2h_prices["home"].append(price)
                    elif name == away:
                        h2h_prices["away"].append(price)
                    elif name == "Draw":
                        h2h_prices["draw"].append(price)
            elif market.get("key") == "totals":
                for oc in market.get("outcomes", []):
                    label = f"{'ТБ' if oc.get('name') == 'Over' else 'ТМ'} ({oc.get('point')})"
                    totals_prices.setdefault(label, []).append(float(oc.get("price", 0)))
    commence = datetime.fromisoformat(raw["commence_time"].replace("Z", "+00:00"))
    return {
        "event_id": raw.get("id"),
        "sport": league[0],
        "league": league[1],
        "espn_path": league[2],
        "sport_key": league[3],
        "home": home,
        "away": away,
        "commence_utc": commence.isoformat(),
        "kickoff_msk": commence.astimezone(MSK).strftime("%d.%m %H:%M МСК"),
        "bookmakers": len(bookmakers),
        "h2h": {k: _median(v) for k, v in h2h_prices.items() if len(v) >= MIN_BOOKMAKERS},
        "totals": {k: _median(v) for k, v in totals_prices.items() if len(v) >= MIN_BOOKMAKERS},
    }


def _prune_old() -> None:
    cutoff = datetime.now(MSK).date() - timedelta(days=SNAPSHOT_KEEP_DAYS)
    for path in SNAP_DIR.glob("*.json"):
        try:
            if datetime.fromisoformat(path.stem).date() < cutoff:
                path.unlink()
        except ValueError:
            continue


def get_daily_snapshot() -> dict:
    """Returns today's snapshot. Calls The Odds API at most once per day (cached in data/odds_snapshots)."""
    today = datetime.now(MSK).date().isoformat()
    cached = load_snapshot(today)
    if cached:
        log.info("Odds snapshot from cache (0 credits)")
        return cached

    now_utc = datetime.now(timezone.utc)
    remaining = _credits_remaining()
    markets = ODDS_MARKETS_FULL if (remaining is None or remaining >= LOW_CREDIT_FLOOR) else ODDS_MARKETS_ECONOMY
    leagues = _active_leagues(now_utc)
    events = []
    for league in leagues:
        try:
            resp = requests.get(
                ODDS_URL.format(key=league[3]),
                params={"apiKey": os.environ["ODDS_API_KEY"], "regions": ODDS_REGION, "markets": markets,
                        "oddsFormat": "decimal", "dateFormat": "iso"},
                timeout=20,
            )
        except requests.RequestException as exc:
            log.warning("Odds request failed for %s: %s", league[3], exc)
            continue
        if resp.headers.get("x-requests-remaining") is not None:
            remaining = int(float(resp.headers["x-requests-remaining"]))
        if resp.status_code != 200:
            log.warning("Odds API %s -> HTTP %s", league[3], resp.status_code)
            continue
        for raw in resp.json():
            start = datetime.fromisoformat(raw["commence_time"].replace("Z", "+00:00"))
            if -3 <= (start - now_utc).total_seconds() / 3600 <= LOOKAHEAD_HOURS:
                events.append(_parse_event(raw, league))

    snap = {
        "date": today,
        "fetched_at": datetime.now(MSK).isoformat(timespec="minutes"),
        "markets": markets,
        "region": ODDS_REGION,
        "leagues": [lg[3] for lg in leagues],
        "credits_remaining": remaining,
        "events": events,
    }
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    snapshot_path(today).write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
    _prune_old()
    log.info("Odds snapshot saved: %d events, leagues=%s, credits left=%s", len(events), snap["leagues"], remaining)
    return snap
