# -*- coding: utf-8 -*-
"""
PRO-SPORTIK v2.1 Armor-Plated The Odds API Client, Discovery, Dynamic Budget & Market Parser:
  1) Single resilient wrapper `odds_api_get`:
       - Mandatory throttling before every request (1.0s standard, 0.8s discovery /events) + 3.0s pause before Stage 1.
       - On HTTP 429 / 5xx: logs exact body snippet (resp.text[:200]), stops immediately on OUT_OF_USAGE_CREDITS,
         otherwise retries up to 3 times with backoff (4s -> 8s -> 15s).
       - Tracks real spent credits strictly from `x-requests-last` header (0 added on non-200 HTTP).
  2) Sliding UTC match window: [now + 1.5h, now + 26.0h] (captures evening EU football + overnight NHL/AHL).
  3) Dynamic daily credit cap from `x-requests-remaining` / days left in month (capped at 15/day) +
     sacred 30-credit reserve exclusively for CLV & /scores settlement.
  4) Strict North America (incl_ot) vs European hockey (regular_time 3-way & >12% divergence guard).
"""
import calendar
import json
import logging
import os
import statistics
import time
from datetime import datetime, timedelta, timezone

import requests

from config import (
    CREDIT_BUDGET_FILE, DENSE_LEAGUE_MIN_MATCHES, DISCOVERY_TARGET_ACTIVE_LEAGUES,
    DISCOVERY_THROTTLE_SEC, EURO_HOCKEY_MAX_SPREAD_PCT, EXCLUDED_EXCHANGES, HOCKEY_INCL_OT_KEYS,
    HOCKEY_REG_ONLY_BOOKS, LEAGUE_META, LEAGUE_ROTATION_FILE, MAX_DAILY_CREDITS,
    MAX_LEAGUES_PER_DAY, MAX_PINNACLE_EDGE_PCT, MAX_QUOTE_AGE_HOURS, MIN_BOOKS_PER_OUTCOME,
    MIN_CLEAN_SOFT_BOOKS_WITH_PIN, MSK, ODDS_MARKETS_ECONOMY, ODDS_MARKETS_STAGE1, ODDS_REGION,
    ODDS_THROTTLE_SEC, SACRED_CREDIT_RESERVE, SNAP_DIR, SNAPSHOT_KEEP_DAYS,
    STAGE1_WARMUP_SLEEP_SEC, STAGE2_TOP_EVENTS, WINDOW_MAX_HOURS, WINDOW_MIN_HOURS,
)

log = logging.getLogger("odds")
SPORTS_URL = "https://api.the-odds-api.com/v4/sports/"
EVENTS_URL = "https://api.the-odds-api.com/v4/sports/{key}/events"
ODDS_URL = "https://api.the-odds-api.com/v4/sports/{key}/odds"
EVENT_ODDS_URL = "https://api.the-odds-api.com/v4/sports/{key}/events/{event_id}/odds"

RETRY_BACKOFFS = (4.0, 8.0, 15.0)


# ---------------------------------------------------------------------------
# Dynamic daily credit budget controller + 30-credit sacred reserve
# ---------------------------------------------------------------------------
def _days_left_in_month(now_msk: datetime) -> int:
    _, last_day = calendar.monthrange(now_msk.year, now_msk.month)
    return max(1, (last_day - now_msk.day) + 1)


def compute_dynamic_daily_cap(credits_remaining, now_msk: datetime = None) -> int:
    """
    Computes safe daily credit ceiling from remaining monthly quota & remaining days in month,
    preserving SACRED_CREDIT_RESERVE (30) and never exceeding MAX_DAILY_CREDITS (15).
    """
    if credits_remaining is None:
        return MAX_DAILY_CREDITS
    now_msk = now_msk or datetime.now(MSK)
    rem = int(credits_remaining)
    if rem <= SACRED_CREDIT_RESERVE:
        return 0
    usable = rem - SACRED_CREDIT_RESERVE
    days_left = _days_left_in_month(now_msk)
    return min(MAX_DAILY_CREDITS, max(0, usable // days_left))


def _load_budget() -> dict:
    today = datetime.now(MSK).date().isoformat()
    if CREDIT_BUDGET_FILE.exists():
        try:
            b = json.loads(CREDIT_BUDGET_FILE.read_text(encoding="utf-8"))
            if b.get("date") == today:
                return b
            # Keep last known remaining credits across day rollover
            return {"date": today, "spent_today": 0, "credits_remaining": b.get("credits_remaining")}
        except ValueError:
            pass
    return {"date": today, "spent_today": 0, "credits_remaining": None}


def _save_budget(budget: dict, dry_run: bool = False) -> None:
    if dry_run:
        return
    CREDIT_BUDGET_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CREDIT_BUDGET_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(budget, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CREDIT_BUDGET_FILE)


def can_spend(cost: int, budget: dict, allow_reserve: bool = False) -> bool:
    """
    allow_reserve=False (Stage 1 & Stage 2 prediction scans):
      - Strictly preserves SACRED_CREDIT_RESERVE (30 credits)
      - Enforces dynamic daily cap (<= 15 credits/day)
    allow_reserve=True (CLV & /scores settlement for already open PENDING bets):
      - Permitted to dip into the 30-credit sacred reserve so open bets always settle cleanly.
    """
    rem = budget.get("credits_remaining")
    if allow_reserve:
        if rem is not None and rem < cost:
            return False
        return True

    if rem is not None and (rem <= SACRED_CREDIT_RESERVE or (rem - cost) < SACRED_CREDIT_RESERVE):
        return False

    dyn_cap = compute_dynamic_daily_cap(rem)
    if budget.get("spent_today", 0) + cost > dyn_cap:
        return False
    return True


def record_spend(budget: dict, actual_cost: int, resp_headers, dry_run: bool = False) -> None:
    """Records ONLY actual credits charged on HTTP 200 (from x-requests-last) and updates remaining."""
    if actual_cost > 0:
        budget["spent_today"] = int(budget.get("spent_today", 0)) + int(actual_cost)
    hdr_rem = resp_headers.get("x-requests-remaining") if resp_headers else None
    if hdr_rem is not None:
        try:
            budget["credits_remaining"] = int(float(hdr_rem))
        except ValueError:
            pass
    _save_budget(budget, dry_run=dry_run)


# ---------------------------------------------------------------------------
# Unified Armor-Plated Odds API HTTP Client
# ---------------------------------------------------------------------------
def odds_api_get(
    url: str,
    params: dict,
    timeout: int = 20,
    throttle_sec: float = ODDS_THROTTLE_SEC,
    budget: dict = None,
    dry_run: bool = False,
) -> tuple:
    """
    Unified HTTP GET wrapper for The Odds API:
      - Sleeps `throttle_sec` before every call.
      - On HTTP 429 or 5xx: logs exact response body snippet (`resp.text[:200]`),
        immediately stops without retry if `OUT_OF_USAGE_CREDITS` is detected,
        otherwise retries up to 3 times (4s -> 8s -> 15s).
      - Reads actual credit charge strictly from `x-requests-last` ONLY on HTTP 200.
    Returns (response_or_None, actual_cost_int, out_of_credits_bool).
    """
    last_resp = None
    for attempt in range(len(RETRY_BACKOFFS) + 1):
        if attempt == 0:
            if throttle_sec > 0:
                time.sleep(throttle_sec)
        else:
            wait_s = RETRY_BACKOFFS[attempt - 1]
            log.warning("Odds API retry %d/%d after %.0fs sleep...", attempt, len(RETRY_BACKOFFS), wait_s)
            time.sleep(wait_s)

        try:
            resp = requests.get(url, params=params, timeout=timeout)
        except requests.RequestException as exc:
            log.warning("Odds API network error (%s) on attempt %d: %s", url.split("?")[0], attempt + 1, exc)
            if attempt == len(RETRY_BACKOFFS):
                return None, 0, False
            continue

        last_resp = resp
        # Always sync remaining header if present (even on 200 or 4xx)
        if budget is not None and resp.headers.get("x-requests-remaining") is not None:
            try:
                budget["credits_remaining"] = int(float(resp.headers["x-requests-remaining"]))
            except ValueError:
                pass

        if resp.status_code == 200:
            actual_cost = 0
            hdr_last = resp.headers.get("x-requests-last")
            if hdr_last is not None:
                try:
                    actual_cost = int(float(hdr_last))
                except ValueError:
                    actual_cost = 0
            if budget is not None:
                record_spend(budget, actual_cost, resp.headers, dry_run=dry_run)
            return resp, actual_cost, False

        body_snip = (resp.text or "")[:200].replace("\n", " ").strip()
        if resp.status_code == 429 or resp.status_code >= 500:
            log.warning("Odds API HTTP %s: %s", resp.status_code, body_snip)
            if "OUT_OF_USAGE_CREDITS" in body_snip.upper():
                log.error("Odds API OUT_OF_USAGE_CREDITS — aborting retries immediately.")
                if budget is not None:
                    budget["credits_remaining"] = 0
                    _save_budget(budget, dry_run=dry_run)
                return resp, 0, True
            if attempt < len(RETRY_BACKOFFS):
                continue
            return resp, 0, False

        # Non-retryable 4xx (e.g. 422 unsupported market, 404, 401): do NOT add credits
        if resp.status_code != 422:
            log.warning("Odds API HTTP %s: %s", resp.status_code, body_snip)
        return resp, 0, False

    return last_resp, 0, False


# ---------------------------------------------------------------------------
# Snapshots & rotation helpers
# ---------------------------------------------------------------------------
def snapshot_path(day_msk: str):
    return SNAP_DIR / f"{day_msk}.json"


def load_snapshot(day_msk: str):
    path = snapshot_path(day_msk)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return None
    return None


def recent_snapshots(days: int = 3) -> list:
    today = datetime.now(MSK).date()
    out = []
    for delta in range(days):
        snap = load_snapshot((today - timedelta(days=delta)).isoformat())
        if snap:
            out.append(snap)
    return out


def _load_rotation() -> dict:
    if LEAGUE_ROTATION_FILE.exists():
        try:
            return json.loads(LEAGUE_ROTATION_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {}


def _save_rotation(rot: dict, dry_run: bool = False) -> None:
    if dry_run:
        return
    LEAGUE_ROTATION_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEAGUE_ROTATION_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rot, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, LEAGUE_ROTATION_FILE)


def league_info_for(sport_key: str, api_title: str = "") -> dict:
    sport = "Хоккей" if sport_key.startswith("icehockey_") else "Футбол"
    meta = LEAGUE_META.get(sport_key)
    if meta:
        ru_title, espn_path, locale, tier = meta
    else:
        ru_title = api_title or sport_key
        espn_path = None
        locale = ("en-GB", "GB", "GB:en", "en")
        tier = "lower"
    return {
        "sport": sport,
        "sport_key": sport_key,
        "league": ru_title,
        "espn_path": espn_path,
        "locale": locale,
        "tier": tier,
    }


def _interleave_discovery_queue(all_sports: list, rot: dict) -> list:
    """
    Orders candidate leagues for 0-credit /events probing by rotation age,
    interleaving ~2 Tier-1 (top) + ~2 lower-division leagues so both tiers appear early
    and we can stop immediately after finding 6 active leagues.
    """
    def rot_key(sp: dict):
        key = sp["key"]
        return (rot.get(key, "2000-01-01"), key)

    tops = sorted([s for s in all_sports if league_info_for(s["key"], s.get("title", ""))["tier"] == "top"], key=rot_key)
    lowers = sorted([s for s in all_sports if league_info_for(s["key"], s.get("title", ""))["tier"] != "top"], key=rot_key)

    queue = []
    i = j = 0
    while i < len(tops) or j < len(lowers):
        for _ in range(2):
            if i < len(tops):
                queue.append(tops[i])
                i += 1
        for _ in range(2):
            if j < len(lowers):
                queue.append(lowers[j])
                j += 1
    return queue


def discover_active_leagues(now_utc: datetime, rot: dict, budget: dict, dry_run: bool = False) -> tuple:
    """
    Sequential, throttled 0-credit discovery:
      - Fetches /v4/sports once.
      - Interleaves Tier-1 & lower leagues in rotation order (~2 top + 2 lower).
      - Probes /events with 0.8s throttle ONLY until DISCOVERY_TARGET_ACTIVE_LEAGUES (6) leagues
        with matches in sliding window [1.5h, 26h] UTC are found — then exits loop immediately!
    Returns (active_leagues_list, discovery_failed_bool, out_of_credits_bool).
    """
    api_key = os.environ["ODDS_API_KEY"]
    resp, _, out_of_credits = odds_api_get(
        SPORTS_URL,
        params={"apiKey": api_key},
        timeout=15,
        throttle_sec=ODDS_THROTTLE_SEC,
        budget=budget,
        dry_run=dry_run,
    )
    if out_of_credits:
        return [], True, True
    if resp is None or resp.status_code != 200:
        log.error("Discovery failed on /v4/sports (status=%s).", getattr(resp, "status_code", "NET_ERR"))
        return [], True, False

    try:
        all_sports = [
            s for s in resp.json()
            if s.get("active") and not s.get("has_outrights")
            and (str(s.get("key", "")).startswith("soccer_") or str(s.get("key", "")).startswith("icehockey_"))
            and "women" not in str(s.get("key", "")).lower()
        ]
    except ValueError as exc:
        log.error("Failed to parse /v4/sports JSON: %s", exc)
        return [], True, False

    ordered = _interleave_discovery_queue(all_sports, rot)
    active = []
    probed = 0

    for sp in ordered:
        if len(active) >= DISCOVERY_TARGET_ACTIVE_LEAGUES:
            break
        key = sp["key"]
        probed += 1
        er, _, ooc = odds_api_get(
            EVENTS_URL.format(key=key),
            params={"apiKey": api_key, "dateFormat": "iso"},
            timeout=12,
            throttle_sec=DISCOVERY_THROTTLE_SEC,
            budget=budget,
            dry_run=dry_run,
        )
        if ooc:
            return active, True, True
        if er is None or er.status_code != 200:
            continue
        try:
            ev_list = er.json()
        except ValueError:
            continue

        cnt = 0
        for ev in ev_list:
            ct = ev.get("commence_time")
            if not ct:
                continue
            dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
            hrs = (dt - now_utc).total_seconds() / 3600.0
            if WINDOW_MIN_HOURS <= hrs <= WINDOW_MAX_HOURS:
                cnt += 1
        if cnt > 0:
            info = league_info_for(key, sp.get("title", ""))
            info["upcoming_count"] = cnt
            active.append(info)

    log.info(
        "Throttled 0-credit discovery: probed %d/%d leagues, found %d active in [%.1fh..%.1fh] UTC window.",
        probed, len(ordered), len(active), WINDOW_MIN_HOURS, WINDOW_MAX_HOURS,
    )
    return active, False, False


def _select_rotated_leagues(active: list, rot: dict, max_leagues: int) -> list:
    """
    Alternates top leagues and lower divisions using least-recently-checked rotation,
    strictly prioritizing dense leagues (>= DENSE_LEAGUE_MIN_MATCHES=4 matches in sliding window).
    Sparse leagues (1-3 matches, e.g. A-League) are only used if there aren't enough dense leagues.
    """
    if not active:
        return []

    def sort_key(lg: dict):
        last = rot.get(lg["sport_key"], "2000-01-01")
        return (last, -lg.get("upcoming_count", 0))

    def pick_balanced(pool: list, already: list, limit: int) -> list:
        selected = list(already)
        seen = {s["sport_key"] for s in selected}
        tops = sorted([a for a in pool if a["tier"] == "top"], key=sort_key)
        lowers = sorted([a for a in pool if a["tier"] != "top"], key=sort_key)

        hockey = [a for a in (tops + lowers) if a["sport"] == "Хоккей"]
        football_top = [a for a in tops if a["sport"] == "Футбол"]
        football_low = [a for a in lowers if a["sport"] == "Футбол"]

        for bucket in (football_top[:1], hockey[:1], football_low[:1], football_top[1:], football_low[1:], hockey[1:]):
            for item in bucket:
                if len(selected) >= limit:
                    return selected
                if item["sport_key"] not in seen:
                    selected.append(item)
                    seen.add(item["sport_key"])
        return selected

    dense = [a for a in active if a.get("upcoming_count", 0) >= DENSE_LEAGUE_MIN_MATCHES]
    sparse = [a for a in active if a.get("upcoming_count", 0) < DENSE_LEAGUE_MIN_MATCHES]

    selected = pick_balanced(dense, [], max_leagues)
    if len(selected) < max_leagues and sparse:
        selected = pick_balanced(sparse, selected, max_leagues)
    return selected[:max_leagues]


# ---------------------------------------------------------------------------
# Bookmaker odds parser (isolates Pinnacle sharp odds vs soft EU bookmakers)
# + Strict North America (incl_ot) vs European Hockey (regular_time / 12% guard)
# ---------------------------------------------------------------------------
def _soft_top3_median_and_median(entries: list) -> tuple:
    """
    entries: list of (price, bookmaker_title).
    Returns (working_odds, median_odds, working_bookmaker_label):
      - Takes median of top-3 available EU bookmakers (2nd-best when >=3 books) to kill single-book spikes.
      - When only 2 books exist, takes the safer lower quote so 1 rogue bookmaker can never create phantom value.
    """
    if not entries:
        return None, None, ""
    s = sorted(entries, key=lambda x: x[0], reverse=True)
    if len(s) >= 3:
        top3 = s[:3]
        work_price = round(statistics.median([x[0] for x in top3]), 2)
        work_book = top3[1][1]
    elif len(s) == 2:
        work_price = round(s[1][0], 2)
        work_book = s[1][1]
    else:
        work_price = round(s[0][0], 2)
        work_book = s[0][1]
    med = round(statistics.median([x[0] for x in s]), 2)
    return work_price, med, work_book


def _format_market_outcome(mkey: str, oc: dict, home: str, away: str) -> tuple:
    """Returns (group_key, outcome_label) so opposing sides stay paired for no-vig calculation."""
    name = str(oc.get("name", ""))
    desc = str(oc.get("description", ""))
    pt = oc.get("point")

    if mkey == "h2h":
        if name == home:
            return "h2h", "П1"
        if name == away:
            return "h2h", "П2"
        if name.lower() == "draw":
            return "h2h", "Х"
        return None, None

    if mkey == "totals" and pt is not None:
        side = "ТБ" if name.lower() == "over" else ("ТМ" if name.lower() == "under" else "")
        if side:
            return f"totals:{pt}", f"{side} ({pt})"
        return None, None

    if mkey == "spreads" and pt is not None:
        sign = f"+{pt}" if float(pt) > 0 else f"{pt}"
        if name == home:
            grp = f"spread:{float(pt):+.2f}"
            return grp, f"Ф1 ({sign})"
        if name == away:
            grp = f"spread:{-float(pt):+.2f}"
            return grp, f"Ф2 ({sign})"
        return None, None

    if mkey == "btts":
        low = name.lower()
        if low == "yes":
            return "btts", "Обе забьют — Да"
        if low == "no":
            return "btts", "Обе забьют — Нет"
        return None, None

    if mkey == "team_totals" and pt is not None:
        team_num = "1" if (desc == home or name == home) else ("2" if (desc == away or name == away) else "")
        side = "ИТБ" if name.lower() == "over" else ("ИТМ" if name.lower() == "under" else "")
        if team_num and side:
            return f"team_totals:{team_num}:{pt}", f"{side}{team_num} ({pt})"
        return None, None

    if mkey == "double_chance":
        low = name.lower()
        if "home" in low and "draw" in low or (home.lower() in low and "draw" in low):
            return "double_chance", "1Х"
        if "away" in low and "draw" in low or (away.lower() in low and "draw" in low):
            return "double_chance", "Х2"
        if ("home" in low and "away" in low) or (home.lower() in low and away.lower() in low):
            return "double_chance", "12"
        return None, None

    return None, None


def _is_fresh_quote(last_update_str: str, now_utc: datetime) -> bool:
    if not last_update_str:
        return True
    try:
        dt = datetime.fromisoformat(last_update_str.replace("Z", "+00:00")).astimezone(timezone.utc)
        return (now_utc - dt).total_seconds() <= MAX_QUOTE_AGE_HOURS * 3600.0
    except ValueError:
        return True


def _matches_book_blacklist(bm_key: str, bm_title: str, blacklist: set) -> bool:
    k = (bm_key or "").strip().lower()
    t = (bm_title or "").strip().lower()
    if k in blacklist or t in blacklist:
        return True
    for tok in blacklist:
        if len(tok) >= 4 and (tok in k or tok in t):
            return True
    return False


def _no_vig_fair_local(prices: dict) -> dict:
    valid = {k: float(v) for k, v in (prices or {}).items() if v and float(v) > 1.01}
    if len(valid) < 2:
        return {}
    inv = {k: 1.0 / v for k, v in valid.items()}
    overround = sum(inv.values())
    if overround <= 0:
        return {}
    return {k: round(overround / imp, 3) for k, imp in inv.items()}


def _detect_reg_only_hockey_books(bookmakers: list) -> set:
    """
    Auto-detects 60-minute regulation hockey bookmakers on an incl_ot match:
      - If a bookmaker's `h2h` market has 3 outcomes (includes Draw) OR
        2-outcome implied sum (1/p1 + 1/p2) < 1.005 -> marks it as 60-min regulation book
        and excludes it from ALL markets (h2h, totals, spreads, team_totals) of this match.
      - Also applies fallback `HOCKEY_REG_ONLY_BOOKS` (checked against both key and title).
    """
    reg_books = set()
    for bm in bookmakers:
        bm_key = str(bm.get("key", "")).lower()
        bm_title = str(bm.get("title", bm_key))
        if bm_key == "pinnacle":
            continue
        if _matches_book_blacklist(bm_key, bm_title, HOCKEY_REG_ONLY_BOOKS):
            reg_books.add(bm_key)
            continue
        for mk in bm.get("markets", []):
            if mk.get("key") != "h2h":
                continue
            outcomes = mk.get("outcomes") or []
            names_low = [str(o.get("name", "")).lower() for o in outcomes]
            if len(outcomes) >= 3 or "draw" in names_low:
                reg_books.add(bm_key)
                break
            if len(outcomes) == 2:
                prices = [float(o.get("price", 0) or 0) for o in outcomes]
                if all(p > 1.01 for p in prices):
                    inv_sum = (1.0 / prices[0]) + (1.0 / prices[1])
                    if inv_sum < 1.005:
                        reg_books.add(bm_key)
                        break
    return reg_books


def _extract_market_groups(
    bookmakers: list,
    home: str,
    away: str,
    is_hockey_incl_ot: bool = False,
    is_euro_hockey: bool = False,
) -> dict:
    """
    Extracts grouped odds across bookmakers:
      - Filters out betting exchanges & offshore books by BOTH `key` and `title.lower()`, plus stale quotes (>6h).
      - North America hockey (`is_hockey_incl_ot=True`): auto-detects & excludes 60-min books (3-way h2h or
        sum(1/p) < 1.005 + fallback list) from ALL markets of this match.
      - European hockey (`is_euro_hockey=True`): keeps EU/Nordic books; rejects totals/spreads if cross-book
        divergence > EURO_HOCKEY_MAX_SPREAD_PCT (12%).
      - Per-book outlier scrubbing BEFORE median: when Pinnacle fair odds exist, drops individual books
        exceeding `pinnacle_fair * 1.10` instead of destroying the entire market due to 1-2 rogue feeds.
      - Keeps compact `clean_soft_prices` and `soft_counts` per outcome.
    """
    now_utc = datetime.now(timezone.utc)
    reg_only_detected = _detect_reg_only_hockey_books(bookmakers) if is_hockey_incl_ot else set()

    raw_groups = {}
    for bm in bookmakers:
        bm_key = str(bm.get("key", "")).lower()
        bm_title = str(bm.get("title", bm_key))
        if _matches_book_blacklist(bm_key, bm_title, EXCLUDED_EXCHANGES):
            continue
        is_pin = bm_key == "pinnacle"
        if is_hockey_incl_ot and not is_pin and bm_key in reg_only_detected:
            continue
        for mk in bm.get("markets", []):
            mkey = mk.get("key", "")
            upd = mk.get("last_update") or bm.get("last_update") or ""
            if not _is_fresh_quote(upd, now_utc):
                continue
            for oc in mk.get("outcomes", []):
                price = float(oc.get("price", 0) or 0)
                if price <= 1.01:
                    continue
                grp_key, label = _format_market_outcome(mkey, oc, home, away)
                if not grp_key or not label:
                    continue
                g = raw_groups.setdefault(
                    grp_key,
                    {"market_key": mkey, "pinnacle": {}, "soft": {}, "all_books": set(), "all_prices": {}},
                )
                g["all_books"].add(bm_key)
                g["all_prices"].setdefault(label, []).append(price)
                if is_pin:
                    g["pinnacle"][label] = round(price, 3)
                else:
                    g["soft"].setdefault(label, []).append((price, bm_title))

    cleaned = {}
    for gkey, g in raw_groups.items():
        if len(g["all_books"]) < 2 and not g["pinnacle"]:
            continue

        # European hockey rule-mismatch guard: reject totals/spreads if books diverge > 12% on same outcome
        if is_euro_hockey and g["market_key"] in ("totals", "spreads", "team_totals"):
            diverged = False
            for lbl, p_list in g["all_prices"].items():
                if len(p_list) >= 2:
                    lo, hi = min(p_list), max(p_list)
                    spread_pct = ((hi - lo) / lo) * 100.0
                    if spread_pct > EURO_HOCKEY_MAX_SPREAD_PCT:
                        log.info(
                            "Euro hockey mismatch guard rejected %s %s (%s): book spread %.1f%% > %.1f%% (%.2f..%.2f)",
                            home, gkey, lbl, spread_pct, EURO_HOCKEY_MAX_SPREAD_PCT, lo, hi,
                        )
                        diverged = True
                        break
            if diverged:
                continue

        pin_fair = _no_vig_fair_local(g["pinnacle"])
        soft_best, soft_med, soft_books, soft_counts, clean_prices = {}, {}, {}, {}, {}

        for lbl, entries in g["soft"].items():
            has_pin_lbl = lbl in pin_fair and pin_fair[lbl] > 1.01
            # Scrub individual rogue bookmakers (> +10% above Pinnacle fair) BEFORE computing median/working price
            if has_pin_lbl:
                cap_price = pin_fair[lbl] * (1.0 + MAX_PINNACLE_EDGE_PCT / 100.0)
                clean_entries = [(pr, bk) for pr, bk in entries if pr <= cap_price]
            else:
                clean_entries = list(entries)

            # Liquidity gate: >= 2 clean soft books when paired with Pinnacle (>=3 total), else >= 3 clean soft books
            min_soft_req = MIN_CLEAN_SOFT_BOOKS_WITH_PIN if has_pin_lbl else MIN_BOOKS_PER_OUTCOME
            if len(clean_entries) < min_soft_req:
                continue

            w_pr, m_pr, w_bk = _soft_top3_median_and_median(clean_entries)
            if w_pr:
                soft_best[lbl] = w_pr
                soft_med[lbl] = m_pr
                soft_books[lbl] = w_bk
                soft_counts[lbl] = len(clean_entries)
                clean_prices[lbl] = {bk: round(pr, 2) for pr, bk in sorted(clean_entries, key=lambda x: x[0], reverse=True)[:8]}

        if not soft_best and not g["pinnacle"]:
            continue
        cleaned[gkey] = {
            "market_key": g["market_key"],
            "pinnacle": g["pinnacle"],
            "soft_best": soft_best,
            "soft_books": soft_books,
            "soft_median": soft_med,
            "soft_counts": soft_counts,
            "clean_soft_prices": clean_prices,
            "books_count": len(g["all_books"]),
        }
    return cleaned


def resolve_hockey_time_scope(sport: str, sport_key: str, market_groups: dict) -> str:
    """
    Determines exact settlement scope:
      - Football -> always "regular_time"
      - North American hockey (NHL/AHL/PWHL/NCAA) -> "incl_ot"
      - European hockey (SHL, Liiga, Mestis, KHL, etc.):
          * If h2h has 3 outcomes (includes Draw 'Х') -> strictly "regular_time" (60 min)
          * Default for European hockey -> "regular_time" (60 min)
    """
    if sport != "Хоккей":
        return "regular_time"
    if sport_key in HOCKEY_INCL_OT_KEYS:
        return "incl_ot"
    # European hockey: explicitly confirm 3-way h2h -> regular_time
    h2h_grp = (market_groups or {}).get("h2h") or {}
    has_draw = ("Х" in (h2h_grp.get("soft_median") or {})) or ("Х" in (h2h_grp.get("pinnacle") or {}))
    if has_draw:
        return "regular_time"
    return "regular_time"


def _parse_event(raw: dict, league_info: dict) -> dict:
    home, away = raw.get("home_team", ""), raw.get("away_team", "")
    sp_key = league_info["sport_key"]
    is_hockey = league_info["sport"] == "Хоккей"
    is_na_hockey = is_hockey and sp_key in HOCKEY_INCL_OT_KEYS
    is_euro_hockey = is_hockey and not is_na_hockey

    bookmakers = raw.get("bookmakers", [])
    groups = _extract_market_groups(
        bookmakers, home, away,
        is_hockey_incl_ot=is_na_hockey,
        is_euro_hockey=is_euro_hockey,
    )
    time_scope = resolve_hockey_time_scope(league_info["sport"], sp_key, groups)

    h2h_flat = {}
    if "h2h" in groups:
        src_h2h = groups["h2h"]["soft_median"] or groups["h2h"]["pinnacle"]
        if "П1" in src_h2h:
            h2h_flat["home"] = src_h2h["П1"]
        if "П2" in src_h2h:
            h2h_flat["away"] = src_h2h["П2"]
        if "Х" in src_h2h:
            h2h_flat["draw"] = src_h2h["Х"]

    totals_flat = {}
    for gk, gv in groups.items():
        if gv["market_key"] == "totals":
            for lbl, pr in (gv["soft_median"] or gv["pinnacle"]).items():
                totals_flat[lbl] = pr

    commence = datetime.fromisoformat(raw["commence_time"].replace("Z", "+00:00"))

    return {
        "event_id": raw.get("id"),
        "sport": league_info["sport"],
        "league": league_info["league"],
        "tier": league_info["tier"],
        "espn_path": league_info["espn_path"],
        "sport_key": sp_key,
        "time_scope": time_scope,
        "home": home,
        "away": away,
        "commence_utc": commence.isoformat(),
        "commence_time": commence.isoformat(),
        "kickoff_msk": commence.astimezone(MSK).strftime("%d.%m %H:%M МСК"),
        "bookmakers": len(bookmakers),
        "h2h": h2h_flat,
        "totals": totals_flat,
        "market_groups": groups,
    }


def _prune_old() -> None:
    cutoff = datetime.now(MSK).date() - timedelta(days=SNAPSHOT_KEEP_DAYS)
    for path in SNAP_DIR.glob("*.json"):
        try:
            if datetime.fromisoformat(path.stem).date() < cutoff:
                path.unlink()
        except ValueError:
            continue


def get_daily_snapshot(dry_run: bool = False) -> dict:
    """
    Stage 1 scan:
      - Checks sacred 30-credit reserve & dynamic daily cap.
      - Runs throttled 0-credit discovery (stops at 6 active leagues in [1.5h..26h] UTC).
      - Sleeps 3.0s between discovery and Stage 1.
      - Fetches h2h,spreads,totals for up to MAX_LEAGUES_PER_DAY alternating top & lower tiers.
      - Sets `critical_api_failure=True` if ALL Stage 1 / discovery requests failed due to API errors.
    """
    today = datetime.now(MSK).date().isoformat()
    cached = load_snapshot(today)
    if cached and cached.get("schema_v") == 2 and not dry_run:
        log.info("Odds snapshot v2 loaded from today's cache (0 credits).")
        return cached

    now_utc = datetime.now(timezone.utc)
    budget = _load_budget()
    rot = _load_rotation()

    # Pre-check sacred 30-credit reserve before any paid scan
    if budget.get("credits_remaining") is not None and budget["credits_remaining"] <= SACRED_CREDIT_RESERVE:
        log.warning(
            "Sacred reserve active (remaining=%s <= %d): skipping prediction scan to protect CLV & settlement.",
            budget["credits_remaining"], SACRED_CREDIT_RESERVE,
        )
        return {
            "schema_v": 2,
            "date": today,
            "fetched_at": datetime.now(MSK).isoformat(timespec="minutes"),
            "active_leagues_discovered": 0,
            "discovered_league_names": [],
            "leagues": [],
            "credits_spent_stage1": 0,
            "credits_remaining": budget.get("credits_remaining"),
            "events": [],
            "reserve_protected": True,
            "critical_api_failure": False,
        }

    active_leagues, discovery_failed, ooc = discover_active_leagues(now_utc, rot, budget, dry_run=dry_run)
    if discovery_failed:
        reason = "OUT_OF_USAGE_CREDITS" if ooc else "Discovery /v4/sports failed"
        return {
            "schema_v": 2,
            "date": today,
            "fetched_at": datetime.now(MSK).isoformat(timespec="minutes"),
            "active_leagues_discovered": 0,
            "discovered_league_names": [],
            "leagues": [],
            "credits_spent_stage1": 0,
            "credits_remaining": budget.get("credits_remaining"),
            "events": [],
            "critical_api_failure": True,
            "failure_reason": reason,
        }

    chosen = _select_rotated_leagues(active_leagues, rot, MAX_LEAGUES_PER_DAY)
    rem = budget.get("credits_remaining")
    dyn_cap = compute_dynamic_daily_cap(rem)
    log.info(
        "Dynamic budget: remaining=%s, daily_cap=%d, spent_today=%d, sacred_reserve=%d",
        rem, dyn_cap, budget.get("spent_today", 0), SACRED_CREDIT_RESERVE,
    )

    if chosen:
        log.info("Warmup pause %.1fs between Discovery and Stage 1...", STAGE1_WARMUP_SLEEP_SEC)
        time.sleep(STAGE1_WARMUP_SLEEP_SEC)

    markets = ODDS_MARKETS_STAGE1 if (rem is None or rem >= SACRED_CREDIT_RESERVE + 25) else ODDS_MARKETS_ECONOMY
    est_cost = len(markets.split(","))
    events = []
    queried_leagues = []
    credits_spent_here = 0
    stage1_attempted = 0
    stage1_failed = 0
    failure_reason = ""

    for lg in chosen:
        if not can_spend(est_cost, budget, allow_reserve=False):
            log.warning(
                "Dynamic credit cap (%d) or sacred reserve (%d) reached (spent=%d, rem=%s) — stopping Stage 1.",
                dyn_cap, SACRED_CREDIT_RESERVE, budget.get("spent_today", 0), budget.get("credits_remaining"),
            )
            break

        stage1_attempted += 1
        resp, actual_cost, hit_ooc = odds_api_get(
            ODDS_URL.format(key=lg["sport_key"]),
            params={
                "apiKey": os.environ["ODDS_API_KEY"],
                "regions": ODDS_REGION,
                "markets": markets,
                "oddsFormat": "decimal",
                "dateFormat": "iso",
            },
            timeout=20,
            throttle_sec=ODDS_THROTTLE_SEC,
            budget=budget,
            dry_run=dry_run,
        )
        credits_spent_here += actual_cost

        if hit_ooc:
            stage1_failed += 1
            failure_reason = "OUT_OF_USAGE_CREDITS"
            break
        if resp is None or resp.status_code != 200:
            stage1_failed += 1
            failure_reason = f"Stage 1 HTTP {getattr(resp, 'status_code', 'NET_ERR')}"
            continue

        queried_leagues.append(lg["sport_key"])
        rot[lg["sport_key"]] = today
        try:
            raw_list = resp.json()
        except ValueError:
            stage1_failed += 1
            failure_reason = "Stage 1 invalid JSON"
            continue

        for raw in raw_list:
            start = datetime.fromisoformat(raw["commence_time"].replace("Z", "+00:00"))
            hrs = (start - now_utc).total_seconds() / 3600.0
            if WINDOW_MIN_HOURS <= hrs <= WINDOW_MAX_HOURS:
                events.append(_parse_event(raw, lg))

    critical_fail = (stage1_attempted > 0 and stage1_failed == stage1_attempted and len(events) == 0)

    snap = {
        "schema_v": 2,
        "date": today,
        "fetched_at": datetime.now(MSK).isoformat(timespec="minutes"),
        "markets": markets,
        "region": ODDS_REGION,
        "active_leagues_discovered": len(active_leagues),
        "discovered_league_names": [f"{a['league']} [{a['tier']}] ({a['upcoming_count']})" for a in active_leagues],
        "leagues": queried_leagues,
        "credits_spent_stage1": credits_spent_here,
        "credits_remaining": budget.get("credits_remaining"),
        "dynamic_daily_cap": dyn_cap,
        "events": events,
        "critical_api_failure": critical_fail,
        "failure_reason": failure_reason if critical_fail else "",
    }
    if not dry_run and not critical_fail:
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        tmp = snapshot_path(today).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, snapshot_path(today))
        _save_rotation(rot, dry_run=False)
        _prune_old()

    log.info(
        "Stage 1 snapshot: %d active leagues found, %d scanned (%s), %d events in [%.1fh..%.1fh], %d real credits spent, remaining=%s",
        len(active_leagues), len(queried_leagues), queried_leagues, len(events),
        WINDOW_MIN_HOURS, WINDOW_MAX_HOURS, credits_spent_here, budget.get("credits_remaining"),
    )
    return snap


def fetch_stage2_extended_markets(top_events: list, dry_run: bool = False, snap: dict = None) -> tuple:
    """
    Stage 2 credit-saving funnel (v2.1.1):
      - Drops redundant `double_chance` (duplicates +0.5 spread from Stage 1).
      - Requests ONLY `btts,team_totals` (2 cr, football) or `team_totals` (1 cr, hockey)
        for max STAGE2_TOP_EVENTS (1) best match of the day, if daily budget permits.
      - Persists merged Stage 2 markets & updated credits_remaining back to today's snapshot file.
    Returns (credits_spent_stage2, latest_credits_remaining).
    """
    budget = _load_budget()
    spent = 0
    merged_any = False

    for ev in top_events[:STAGE2_TOP_EVENTS]:
        if ev["sport"] == "Футбол":
            market_sets = [("btts,team_totals", 2)]
        else:
            market_sets = [("team_totals", 1)]

        is_hockey = ev["sport"] == "Хоккей"
        is_na_hockey = is_hockey and ev.get("sport_key") in HOCKEY_INCL_OT_KEYS
        is_euro_hockey = is_hockey and not is_na_hockey

        for m_str, est_cost in market_sets:
            if not can_spend(est_cost, budget, allow_reserve=False):
                log.info(
                    "Stage 2 skipped for %s (budget spent=%d, rem=%s).",
                    ev["home"], budget.get("spent_today", 0), budget.get("credits_remaining"),
                )
                return spent, budget.get("credits_remaining")

            resp, actual_cost, hit_ooc = odds_api_get(
                EVENT_ODDS_URL.format(key=ev["sport_key"], event_id=ev["event_id"]),
                params={
                    "apiKey": os.environ["ODDS_API_KEY"],
                    "regions": ODDS_REGION,
                    "markets": m_str,
                    "oddsFormat": "decimal",
                },
                timeout=18,
                throttle_sec=ODDS_THROTTLE_SEC,
                budget=budget,
                dry_run=dry_run,
            )
            spent += actual_cost
            if hit_ooc:
                return spent, budget.get("credits_remaining")
            if resp is None or resp.status_code != 200:
                break

            try:
                data = resp.json()
            except ValueError:
                break

            ext_groups = _extract_market_groups(
                data.get("bookmakers", []), ev["home"], ev["away"],
                is_hockey_incl_ot=is_na_hockey,
                is_euro_hockey=is_euro_hockey,
            )
            ev.setdefault("market_groups", {}).update(ext_groups)
            merged_any = True
            log.info(
                "Stage 2 extended markets merged for %s vs %s: %d groups (%d real credits).",
                ev["home"], ev["away"], len(ext_groups), actual_cost,
            )
            break

    rem_after = budget.get("credits_remaining")
    if snap is not None:
        snap["credits_spent_stage2"] = int(snap.get("credits_spent_stage2", 0)) + spent
        if rem_after is not None:
            snap["credits_remaining"] = rem_after
        if not dry_run and (merged_any or spent > 0) and snap.get("date"):
            try:
                SNAP_DIR.mkdir(parents=True, exist_ok=True)
                target = snapshot_path(snap["date"])
                tmp = target.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, target)
            except OSError as exc:
                log.warning("Failed to persist Stage 2 markets into snapshot: %s", exc)

    return spent, rem_after
