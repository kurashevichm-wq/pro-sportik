# -*- coding: utf-8 -*-
"""
Dynamic League Discovery + Strict 14-Credit Daily Budget Controller + Two-Stage Odds Funnel:
  - Free GET /v4/sports (0 credits) discovers ALL active soccer_* and icehockey_* leagues (top + lower tiers).
  - Free GET /v4/sports/{key}/events (0 credits) finds which leagues actually have upcoming matches today.
  - Fair rotation (data/league_rotation.json) alternates top and lower leagues within MAX_DAILY_CREDITS (14).
  - Stage 1 requests h2h,spreads,totals (3 credits/league), isolating Pinnacle sharp odds vs soft EU bookmakers.
  - Stage 2 fetches targeted extended markets (/events/{id}/odds) ONLY for top 2-3 candidate matches.
"""
import json
import logging
import os
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

from config import (
    CREDIT_BUDGET_FILE, EXCLUDED_EXCHANGES, HOCKEY_INCL_OT_KEYS, HOCKEY_REG_ONLY_BOOKS, LEAGUE_META,
    LEAGUE_ROTATION_FILE, LOOKAHEAD_HOURS, LOW_CREDIT_FLOOR, MAX_DAILY_CREDITS, MAX_LEAGUES_PER_DAY,
    MAX_QUOTE_AGE_HOURS, MIN_BOOKMAKERS, MSK, ODDS_MARKETS_ECONOMY, ODDS_MARKETS_STAGE1, ODDS_REGION,
    SNAP_DIR, SNAPSHOT_KEEP_DAYS,
)

log = logging.getLogger("odds")
SPORTS_URL = "https://api.the-odds-api.com/v4/sports/"
EVENTS_URL = "https://api.the-odds-api.com/v4/sports/{key}/events"
ODDS_URL = "https://api.the-odds-api.com/v4/sports/{key}/odds"
EVENT_ODDS_URL = "https://api.the-odds-api.com/v4/sports/{key}/events/{event_id}/odds"


# ---------------------------------------------------------------------------
# Strict daily credit budget controller (MAX_DAILY_CREDITS = 14)
# ---------------------------------------------------------------------------
def _load_budget() -> dict:
    today = datetime.now(MSK).date().isoformat()
    if CREDIT_BUDGET_FILE.exists():
        try:
            b = json.loads(CREDIT_BUDGET_FILE.read_text(encoding="utf-8"))
            if b.get("date") == today:
                return b
        except ValueError:
            pass
    return {"date": today, "spent_today": 0, "credits_remaining": None}


def _save_budget(budget: dict, dry_run: bool = False) -> None:
    if dry_run:
        return
    CREDIT_BUDGET_FILE.parent.mkdir(parents=True, exist_ok=True)
    CREDIT_BUDGET_FILE.write_text(json.dumps(budget, ensure_ascii=False, indent=2), encoding="utf-8")


def can_spend(cost: int, budget: dict) -> bool:
    if budget["spent_today"] + cost > MAX_DAILY_CREDITS:
        return False
    rem = budget.get("credits_remaining")
    if rem is not None and (rem - cost) < LOW_CREDIT_FLOOR:
        return False
    return True


def record_spend(budget: dict, cost: int, resp_headers, dry_run: bool = False) -> None:
    budget["spent_today"] = int(budget.get("spent_today", 0)) + cost
    hdr_rem = resp_headers.get("x-requests-remaining") if resp_headers else None
    if hdr_rem is not None:
        try:
            budget["credits_remaining"] = int(float(hdr_rem))
        except ValueError:
            pass
    _save_budget(budget, dry_run=dry_run)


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
    LEAGUE_ROTATION_FILE.write_text(json.dumps(rot, ensure_ascii=False, indent=2), encoding="utf-8")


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


def discover_active_leagues(now_utc: datetime) -> tuple:
    """
    0-credit discovery of ALL active soccer_* and icehockey_* leagues that actually have matches
    in the next LOOKAHEAD_HOURS.
    Returns (active_leagues_list, credits_remaining_or_None).
    """
    api_key = os.environ["ODDS_API_KEY"]
    rem = None
    try:
        r = requests.get(SPORTS_URL, params={"apiKey": api_key}, timeout=15)
        if r.headers.get("x-requests-remaining") is not None:
            rem = int(float(r.headers["x-requests-remaining"]))
        if r.status_code != 200:
            return [], rem
        all_sports = [
            s for s in r.json()
            if s.get("active") and not s.get("has_outrights")
            and (str(s.get("key", "")).startswith("soccer_") or str(s.get("key", "")).startswith("icehockey_"))
            and "women" not in str(s.get("key", "")).lower()
        ]
    except (requests.RequestException, ValueError) as exc:
        log.warning("Failed to list sports: %s", exc)
        return [], rem

    def check_events(sp: dict):
        key = sp["key"]
        try:
            er = requests.get(EVENTS_URL.format(key=key), params={"apiKey": api_key, "dateFormat": "iso"}, timeout=12)
            if er.status_code != 200:
                return None
            cnt = 0
            for ev in er.json():
                ct = ev.get("commence_time")
                if not ct:
                    continue
                dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                hrs = (dt - now_utc).total_seconds() / 3600.0
                if 0.5 <= hrs <= LOOKAHEAD_HOURS:
                    cnt += 1
            if cnt > 0:
                info = league_info_for(key, sp.get("title", ""))
                info["upcoming_count"] = cnt
                return info
        except (requests.RequestException, ValueError):
            return None
        return None

    active = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        for res in pool.map(check_events, all_sports):
            if res:
                active.append(res)

    log.info("Dynamic 0-credit discovery: %d active football/hockey leagues have matches today.", len(active))
    return active, rem


def _select_rotated_leagues(active: list, rot: dict, max_leagues: int) -> list:
    """Alternates top leagues and lower divisions using least-recently-checked rotation."""
    if not active:
        return []

    def sort_key(lg: dict):
        last = rot.get(lg["sport_key"], "2000-01-01")
        return (last, -lg["upcoming_count"])

    tops = sorted([a for a in active if a["tier"] == "top"], key=sort_key)
    lowers = sorted([a for a in active if a["tier"] != "top"], key=sort_key)

    selected = []
    # Guarantee diversity: mix top + lower, and include both hockey & football when active
    hockey = [a for a in (tops + lowers) if a["sport"] == "Хоккей"]
    football_top = [a for a in tops if a["sport"] == "Футбол"]
    football_low = [a for a in lowers if a["sport"] == "Футбол"]

    for bucket in (football_top[:1], hockey[:1], football_low[:1], football_top[1:], football_low[1:], hockey[1:]):
        for item in bucket:
            if len(selected) >= max_leagues:
                break
            if item["sport_key"] not in {s["sport_key"] for s in selected}:
                selected.append(item)
    return selected[:max_leagues]


# ---------------------------------------------------------------------------
# Bookmaker odds parser (isolates Pinnacle sharp odds vs soft EU bookmakers)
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
        work_book = top3[1][1]  # exact median bookmaker of top-3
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
        # Pair complementary spreads (e.g. home -1.5 & away +1.5 share group abs(pt))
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


def _extract_market_groups(bookmakers: list, home: str, away: str, is_hockey_incl_ot: bool = False) -> dict:
    """
    Returns dict:
      group_key -> {
        "market_key": ...,
        "pinnacle": {label: price},
        "soft_best": {label: top3_median_price},
        "soft_books": {label: bookmaker_title},
        "soft_median": {label: market_median_price},
        "books_count": int
      }
    Filters out betting exchanges, stale quotes (>6h), and 60-min-only EU books on incl_ot hockey.
    """
    now_utc = datetime.now(timezone.utc)
    raw_groups = {}
    for bm in bookmakers:
        bm_key = str(bm.get("key", "")).lower()
        bm_title = str(bm.get("title", bm_key))
        if bm_key in EXCLUDED_EXCHANGES:
            continue
        is_pin = bm_key == "pinnacle"
        for mk in bm.get("markets", []):
            mkey = mk.get("key", "")
            # Prevent 60-min EU regulation hockey h2h/totals/spreads from polluting incl_ot Pinnacle comparison
            if is_hockey_incl_ot and not is_pin and mkey in ("h2h", "totals", "spreads", "team_totals") and bm_key in HOCKEY_REG_ONLY_BOOKS:
                continue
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
                g = raw_groups.setdefault(grp_key, {"market_key": mkey, "pinnacle": {}, "soft": {}, "all_books": set()})
                g["all_books"].add(bm_key)
                if is_pin:
                    g["pinnacle"][label] = round(price, 3)
                else:
                    g["soft"].setdefault(label, []).append((price, bm_title))

    cleaned = {}
    for gkey, g in raw_groups.items():
        if len(g["all_books"]) < 2 and not g["pinnacle"]:
            continue
        soft_best, soft_med, soft_books = {}, {}, {}
        for lbl, entries in g["soft"].items():
            w_pr, m_pr, w_bk = _soft_top3_median_and_median(entries)
            if w_pr:
                soft_best[lbl] = w_pr
                soft_med[lbl] = m_pr
                soft_books[lbl] = w_bk
        cleaned[gkey] = {
            "market_key": g["market_key"],
            "pinnacle": g["pinnacle"],
            "soft_best": soft_best,
            "soft_books": soft_books,
            "soft_median": soft_med,
            "books_count": len(g["all_books"]),
        }
    return cleaned


def _parse_event(raw: dict, league_info: dict) -> dict:
    home, away = raw.get("home_team", ""), raw.get("away_team", "")
    sp_key = league_info["sport_key"]
    time_scope = "incl_ot" if (league_info["sport"] == "Хоккей" and sp_key in HOCKEY_INCL_OT_KEYS) else "regular_time"
    bookmakers = raw.get("bookmakers", [])
    groups = _extract_market_groups(bookmakers, home, away, is_hockey_incl_ot=(time_scope == "incl_ot"))

    # Keep flat h2h & totals for backward compatibility (broken_line.py & snapshot inspection)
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
    Stage 1 scan: dynamically discovers active leagues (0 credits), selects up to MAX_LEAGUES_PER_DAY
    alternating top & lower tiers, and fetches h2h,spreads,totals within MAX_DAILY_CREDITS (14).
    """
    today = datetime.now(MSK).date().isoformat()
    cached = load_snapshot(today)
    if cached and cached.get("schema_v") == 2:
        log.info("Odds snapshot v2 loaded from today's cache (0 credits).")
        return cached

    now_utc = datetime.now(timezone.utc)
    budget = _load_budget()
    active_leagues, rem = discover_active_leagues(now_utc)
    if rem is not None:
        budget["credits_remaining"] = rem

    rot = _load_rotation()
    chosen = _select_rotated_leagues(active_leagues, rot, MAX_LEAGUES_PER_DAY)

    markets = ODDS_MARKETS_STAGE1 if (rem is None or rem >= LOW_CREDIT_FLOOR + 20) else ODDS_MARKETS_ECONOMY
    cost_per_league = len(markets.split(","))
    events = []
    queried_leagues = []
    credits_spent_here = 0

    for lg in chosen:
        if not can_spend(cost_per_league, budget):
            log.warning("Daily credit budget cap (%d) reached — stopping Stage 1 scan.", MAX_DAILY_CREDITS)
            break
        try:
            resp = requests.get(
                ODDS_URL.format(key=lg["sport_key"]),
                params={
                    "apiKey": os.environ["ODDS_API_KEY"],
                    "regions": ODDS_REGION,
                    "markets": markets,
                    "oddsFormat": "decimal",
                    "dateFormat": "iso",
                },
                timeout=20,
            )
        except requests.RequestException as exc:
            log.warning("Odds request failed for %s: %s", lg["sport_key"], exc)
            continue

        record_spend(budget, cost_per_league, resp.headers, dry_run=dry_run)
        credits_spent_here += cost_per_league
        if resp.status_code != 200:
            log.warning("Odds API %s -> HTTP %s", lg["sport_key"], resp.status_code)
            continue

        queried_leagues.append(lg["sport_key"])
        rot[lg["sport_key"]] = today
        for raw in resp.json():
            start = datetime.fromisoformat(raw["commence_time"].replace("Z", "+00:00"))
            if -2 <= (start - now_utc).total_seconds() / 3600.0 <= LOOKAHEAD_HOURS:
                events.append(_parse_event(raw, lg))

    snap = {
        "schema_v": 2,
        "date": today,
        "fetched_at": datetime.now(MSK).isoformat(timespec="minutes"),
        "markets": markets,
        "region": ODDS_REGION,
        "active_leagues_discovered": len(active_leagues),
        "leagues": queried_leagues,
        "credits_spent_stage1": credits_spent_here,
        "credits_remaining": budget.get("credits_remaining"),
        "events": events,
    }
    if not dry_run:
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        snapshot_path(today).write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        _save_rotation(rot, dry_run=False)
        _prune_old()

    log.info(
        "Stage 1 snapshot: %d active leagues found, %d scanned (%s), %d events, %d credits spent, remaining=%s",
        len(active_leagues), len(queried_leagues), queried_leagues, len(events), credits_spent_here, budget.get("credits_remaining"),
    )
    return snap


def fetch_stage2_extended_markets(top_events: list, dry_run: bool = False) -> int:
    """
    Stage 2 credit-saving funnel:
    Fetches targeted extended markets ONLY for top 2-3 most promising matches of the day:
      - Football: btts, team_totals (and double_chance when supported)
      - Hockey: team_totals (spreads & totals already present from Stage 1)
    Strictly enforces MAX_DAILY_CREDITS = 14. Returns credits spent in Stage 2.
    """
    budget = _load_budget()
    spent = 0

    for ev in top_events:
        if ev["sport"] == "Футбол":
            market_sets = [("btts,team_totals,double_chance", 3), ("btts,team_totals", 2)]
        else:
            market_sets = [("team_totals", 1)]

        for m_str, cost in market_sets:
            if not can_spend(cost, budget):
                log.info("Stage 2 skipped for %s (daily credit budget %d/%d).", ev["home"], budget["spent_today"], MAX_DAILY_CREDITS)
                return spent
            try:
                resp = requests.get(
                    EVENT_ODDS_URL.format(key=ev["sport_key"], event_id=ev["event_id"]),
                    params={
                        "apiKey": os.environ["ODDS_API_KEY"],
                        "regions": ODDS_REGION,
                        "markets": m_str,
                        "oddsFormat": "decimal",
                    },
                    timeout=18,
                )
            except requests.RequestException as exc:
                log.warning("Stage 2 request failed for %s: %s", ev["event_id"], exc)
                break

            if resp.status_code == 422:
                # Market key (e.g. double_chance) not available on this league -> fallback to next tuple (0 credits charged on 422)
                continue
            record_spend(budget, cost, resp.headers, dry_run=dry_run)
            spent += cost
            if resp.status_code != 200:
                break

            data = resp.json()
            ext_groups = _extract_market_groups(
                data.get("bookmakers", []), ev["home"], ev["away"],
                is_hockey_incl_ot=(ev.get("time_scope") == "incl_ot"),
            )
            ev.setdefault("market_groups", {}).update(ext_groups)
            log.info("Stage 2 extended markets merged for %s vs %s: %d groups (%d credits).",
                     ev["home"], ev["away"], len(ext_groups), cost)
            break

    return spent
