# -*- coding: utf-8 -*-
"""
Unified Rock-Solid Settlement Engine (Requirement #5):
- Full support for ALL markets: h2h, double_chance, totals, team_totals, spreads, btts.
- Strict separation of time_scope:
    * "regular_time" ("Основное время") -> grades using reg_score (90 min football / 60 min 3 periods hockey)
    * "incl_ot"      ("С учётом ОТ")    -> grades using final_score (including OT & shootout)
- Statuses: WIN, LOSS, VOID (push / postponed >48h), HALF_WIN, HALF_LOSS (Asian .25 / .75 lines).
- Exact profit_units calculation (in flat 1-unit terms: +0.83, -1.0, 0.0, +0.415, -0.5).
- Fallback score lookup via Gemini + Google Search for lower leagues missing from ESPN.
"""
import logging
import os
import re
from datetime import datetime, timezone

import requests

import espn
import odds_snapshot
from config import ODDS_THROTTLE_SEC, STALE_PENDING_HOURS
from gemini_client import GeminiError, call_json

log = logging.getLogger("settlement")
SCORES_URL = "https://api.the-odds-api.com/v4/sports/{sport_key}/scores/"


def parse_score_pair(score_str):
    if not score_str or ":" not in str(score_str):
        return None, None
    try:
        a, b = str(score_str).strip().split(":", 1)
        return int(a.strip()), int(b.strip())
    except ValueError:
        return None, None


def compute_profit_units(status: str, odds: float) -> float:
    od = float(odds or 1.0)
    if status == "WIN":
        return round(od - 1.0, 4)
    if status == "HALF_WIN":
        return round(0.5 * (od - 1.0), 4)
    if status == "VOID":
        return 0.0
    if status == "HALF_LOSS":
        return -0.5
    if status == "LOSS":
        return -1.0
    return 0.0


def _grade_numeric_line(actual_val: float, side: str, line: float) -> str:
    """
    Grades Over/Under ('OVER'/'UNDER') or Spread ('SPREAD': actual_val = team_diff + handicap)
    including exact push (VOID) and quarter Asian lines (.25 / .75 -> HALF_WIN / HALF_LOSS).
    """
    # Check quarter Asian line (.25 or .75)
    frac = round(abs(line) - int(abs(line)), 2)
    if frac in (0.25, 0.75):
        lo, hi = round(line - 0.25, 2), round(line + 0.25, 2)
        r1 = _grade_numeric_line(actual_val, side, lo)
        r2 = _grade_numeric_line(actual_val, side, hi)
        pair = {r1, r2}
        if pair == {"WIN"}:
            return "WIN"
        if pair == {"LOSS"}:
            return "LOSS"
        if pair == {"WIN", "VOID"}:
            return "HALF_WIN"
        if pair == {"LOSS", "VOID"}:
            return "HALF_LOSS"
        return "VOID"

    if side == "SPREAD":
        adjusted = actual_val + line
        if abs(adjusted) < 1e-9:
            return "VOID"
        return "WIN" if adjusted > 0 else "LOSS"

    if abs(actual_val - line) < 1e-9:
        return "VOID"
    if side == "OVER":
        return "WIN" if actual_val > line else "LOSS"
    return "WIN" if actual_val < line else "LOSS"


def grade_pick(
    market: str,
    time_scope: str,
    reg_score: str,
    final_score: str,
    odds: float = 1.80,
    postponed_over_48h: bool = False,
) -> tuple:
    """
    Grades a single pick cleanly and returns (status, profit_units).
    time_scope accepts 'regular_time' / 'Основное время' OR 'incl_ot' / 'С учётом ОТ'.
    """
    if postponed_over_48h:
        return "VOID", 0.0

    scope_low = (time_scope or "regular_time").lower()
    use_ot = ("incl_ot" in scope_low) or ("с учётом от" in scope_low) or ("с учетом от" in scope_low)

    chosen_score = final_score if use_ot else (reg_score or final_score)
    h, a = parse_score_pair(chosen_score)
    if h is None or a is None:
        return None, 0.0

    m = (market or "").strip()
    m_up = m.upper()

    # 1. BTTS («Обе забьют — Да» / «Обе забьют — Нет» / «ОЗ — Да» / «ОЗ — Нет»)
    if "ОБЕ ЗАБЬЮТ" in m_up or m_up.startswith("ОЗ"):
        both_scored = (h > 0 and a > 0)
        want_yes = ("ДА" in m_up) and ("НЕТ" not in m_up)
        status = "WIN" if (both_scored == want_yes) else "LOSS"
        return status, compute_profit_units(status, odds)

    # 2. Individual Team Totals («ИТБ1 (1.5)», «ИТМ2 (2.5)», «ИТБ 1 (1.5)», «ИТМ 2 (1.5)»)
    it_match = re.search(r"(ИТБ|ИТМ)\s*(1|2)\s*\(?([0-9]+(?:\.[0-9]+)?)\)?", m_up)
    if it_match:
        side = "OVER" if it_match.group(1) == "ИТБ" else "UNDER"
        team_idx = it_match.group(2)
        line = float(it_match.group(3))
        team_goals = float(h if team_idx == "1" else a)
        status = _grade_numeric_line(team_goals, side, line)
        return status, compute_profit_units(status, odds)

    # 3. Match Totals («ТБ (6.0)», «ТМ (2.5)», «Тотал больше 2.5»)
    tot_match = re.search(r"(ТБ|ТМ)\s*\(?([0-9]+(?:\.[0-9]+)?)\)?", m_up)
    if tot_match:
        side = "OVER" if tot_match.group(1) == "ТБ" else "UNDER"
        line = float(tot_match.group(2))
        status = _grade_numeric_line(float(h + a), side, line)
        return status, compute_profit_units(status, odds)

    # 4. Spreads / Handicaps («Ф1 (0)», «Ф1 (-1.5)», «Ф2 (+1.5)», «Фора 1 (-0.5)», «Фора 2 (+1)»)
    sp_match = re.search(r"(?:ФОРА|Ф)\s*(1|2)\s*\(([+-]?[0-9]+(?:\.[0-9]+)?)\)", m_up)
    if sp_match:
        team_idx = sp_match.group(1)
        hcp = float(sp_match.group(2))
        diff = float(h - a) if team_idx == "1" else float(a - h)
        status = _grade_numeric_line(diff, "SPREAD", hcp)
        return status, compute_profit_units(status, odds)

    # 5. Double Chance («1Х», «1X», «Х2», «X2», «12»)
    if re.search(r"\b(1Х|1X)\b", m_up):
        status = "WIN" if h >= a else "LOSS"
        return status, compute_profit_units(status, odds)
    if re.search(r"\b(Х2|X2)\b", m_up):
        status = "WIN" if a >= h else "LOSS"
        return status, compute_profit_units(status, odds)
    if re.search(r"\b12\b", m_up):
        status = "WIN" if h != a else "LOSS"
        return status, compute_profit_units(status, odds)

    # 6. Moneyline / 1X2 («П1», «П2», «Х» / «Ничья»)
    if re.search(r"\bП1\b", m_up):
        status = "WIN" if h > a else "LOSS"
        return status, compute_profit_units(status, odds)
    if re.search(r"\bП2\b", m_up):
        status = "WIN" if a > h else "LOSS"
        return status, compute_profit_units(status, odds)
    if re.search(r"\b(Х|X|НИЧЬЯ)\b", m_up):
        status = "WIN" if h == a else "LOSS"
        return status, compute_profit_units(status, odds)

    return None, 0.0


def _match_score_event(events: list, pick: dict):
    """
    Two-pass matcher:
      1) Strict exact match by `event_id` (independent of team spelling).
      2) Fuzzy fallback by home_en / away_en via `espn.same_team`.
    """
    eid = pick.get("event_id")
    if eid:
        for ev in events:
            if ev.get("id") == eid:
                return ev
    home_en = pick.get("home_en") or ""
    away_en = pick.get("away_en") or ""
    if home_en and away_en:
        for ev in events:
            if espn.same_team(ev.get("home_team", ""), home_en) and espn.same_team(ev.get("away_team", ""), away_en):
                return ev
    return None


def _fetch_odds_api_score(pick: dict, hours_since_kickoff: float, dry_run: bool = False):
    """
    Intermediate fallback between ESPN and Gemini Search:
    Calls The Odds API /v4/sports/{sport_key}/scores/?daysFrom=3 ONLY when ESPN did not find the completed match.
    Uses the unified throttled client with `allow_reserve=True` so open bets always settle.
    """
    sp_key = pick.get("sport_key")
    eid = pick.get("event_id")
    if not sp_key or not eid:
        return None
    budget = odds_snapshot._load_budget()
    days_from = 1 if hours_since_kickoff < 22.0 else 3
    est_cost = 1 if days_from == 1 else 2
    if not odds_snapshot.can_spend(est_cost, budget, allow_reserve=True):
        log.warning("Odds API /scores skipped: remaining credits exhausted (%s).", budget.get("credits_remaining"))
        return None

    resp, _, _ = odds_snapshot.odds_api_get(
        SCORES_URL.format(sport_key=sp_key),
        params={"apiKey": os.environ["ODDS_API_KEY"], "daysFrom": days_from},
        timeout=15,
        throttle_sec=ODDS_THROTTLE_SEC,
        budget=budget,
        dry_run=dry_run,
    )
    if resp is None or resp.status_code != 200:
        return None

    try:
        events = resp.json()
    except ValueError:
        return None

    ev = _match_score_event(events, pick)
    if not ev:
        return None
    if not ev.get("completed"):
        return {"completed": False}
    scores = ev.get("scores") or []
    h_val = next((s.get("score") for s in scores if s.get("name") == ev.get("home_team")), None)
    a_val = next((s.get("score") for s in scores if s.get("name") == ev.get("away_team")), None)
    if h_val is not None and a_val is not None:
        sc = f"{int(float(h_val))}:{int(float(a_val))}"
        log.info("Lower-league score resolved via The Odds API /scores: %s -> %s", pick.get("match"), sc)
        return {
            "completed": True,
            "postponed_over_48h": False,
            "reg_score": sc,
            "final_score": sc,
            "boxscore": {},
        }
    return None


def fetch_score_with_fallback(pick: dict, dry_run: bool = False) -> dict:
    """
    3-tier score resolution + 96h stale-PENDING guard:
      1) Primary: free ESPN scoreboard (0 credits) -> exact reg_score + final_score.
      2) Intermediate fallback: The Odds API /v4/sports/{sport_key}/scores/?daysFrom=3 (exact event_id first).
      3) Last resort: Gemini with live Google Search Grounding.
      4) If > 96 hours passed after commence_time and still unresolved -> returns {"completed": False, "needs_review": True}.
    """
    if pick.get("needs_review"):
        return {"completed": False, "needs_review": True}

    now_utc = datetime.now(timezone.utc)
    commence_raw = pick.get("commence_time") or pick.get("commence_utc")
    center = (
        datetime.fromisoformat(commence_raw.replace("Z", "+00:00")).astimezone(timezone.utc)
        if commence_raw
        else datetime.fromisoformat(pick["date"] + "T12:00:00+00:00")
    )
    hours_since_kickoff = (now_utc - center).total_seconds() / 3600.0
    if hours_since_kickoff < 2.2:
        return {"completed": False}

    espn_path = pick.get("espn_path") or ""
    home_en = pick.get("home_en") or pick["match"].split("—")[0].strip()
    away_en = pick.get("away_en") or pick["match"].split("—")[-1].strip()

    if espn_path:
        events = espn.events_around(espn_path, center, days_back=1, days_fwd=1)
        ev = espn.find_event(events, home_en, away_en, center, max_hours=30.0)
        if ev:
            if ev.get("postponed") and hours_since_kickoff >= 48.0:
                return {"completed": True, "postponed_over_48h": True, "reg_score": None, "final_score": None, "boxscore": {}}
            if ev.get("completed") and ev.get("final_score"):
                box = espn.summary_stats(espn_path, ev["espn_id"])
                return {
                    "completed": True,
                    "postponed_over_48h": False,
                    "reg_score": ev.get("reg_score") or ev["final_score"],
                    "final_score": ev["final_score"],
                    "boxscore": box,
                }
            if hours_since_kickoff <= STALE_PENDING_HOURS:
                return {"completed": False}

    # Tier 2: The Odds API /scores fallback (for lower leagues missing from ESPN)
    odds_res = _fetch_odds_api_score(pick, hours_since_kickoff, dry_run=dry_run)
    if odds_res is not None and (odds_res.get("completed") or hours_since_kickoff <= STALE_PENDING_HOURS):
        return odds_res

    # Tier 3: Gemini Search last resort (only after kickoff + 3h)
    if hours_since_kickoff >= 3.0:
        prompt = f"""Найди точный официальный итоговый счёт матча:
Вид спорта: {pick.get('sport')} | Лига: {pick.get('league')}
Матч: {home_en} vs {away_en} ({pick.get('match')}), дата старта: {pick.get('date')}.
Верни строго JSON:
{{
  "completed": true/false,
  "postponed_over_48h": true/false,
  "reg_score": "счёт строго в основное время (90 мин футбол / 60 мин 3 периода хоккей), например '3:3', или null",
  "final_score": "финальный счёт с учётом ОТ/буллитов, например '4:3', или null"
}}
Если матч еще не завершен или точный счёт неизвестен — верни {{"completed": false}}."""
        try:
            res, model = call_json(prompt, tier="fast", temperature=0.0, use_search=True)
            log.info("Lower-league fallback score lookup via %s for %s: %s", model, pick.get("match"), res)
            if res.get("completed") and (res.get("final_score") or res.get("postponed_over_48h")):
                return {
                    "completed": True,
                    "postponed_over_48h": bool(res.get("postponed_over_48h")),
                    "reg_score": res.get("reg_score") or res.get("final_score"),
                    "final_score": res.get("final_score") or res.get("reg_score"),
                    "boxscore": {},
                }
        except GeminiError as exc:
            log.warning("Fallback score lookup failed for %s: %s", pick.get("match"), exc)

    if hours_since_kickoff > STALE_PENDING_HOURS:
        log.warning(
            "Stale PENDING guard (>%.0fh): marking %s (%s) as needs_review=True to stop daily API retries.",
            STALE_PENDING_HOURS, pick.get("match"), pick.get("id"),
        )
        return {"completed": False, "needs_review": True}
    return {"completed": False}
