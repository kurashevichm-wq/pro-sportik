# -*- coding: utf-8 -*-
"""
Self-learning & error-filtering engine (Requirement #3):
1. Daily weight calibration across leagues, market types, odds buckets and triggers (with >=15 sample noise floor).
2. Post-match analysis combining score + real match stats (xG/shots/cards/saves) + Closing Line Value (CLV).
3. Mandatory pre-publication gate rejecting any candidate that repeats an active systemic error in lessons_hidden.json.
"""
import json
import logging
import re
from datetime import datetime, timedelta

from config import (
    FLAT_STAKE, LEARNING_MIN_SAMPLES, LEARNING_PAUSE_CLV_PCT, LEARNING_PAUSE_DAYS, LEARNING_PAUSE_ROI_PCT,
    LEARNING_PAUSE_SAMPLES, LEARNING_WEIGHTS_FILE, LESSONS_FILE, MIN_MATH_EDGE_PCT, MSK, PENALIZED_MATH_EDGE_PCT,
)

log = logging.getLogger("learning")


def classify_market_type(market: str) -> str:
    m = (market or "").upper().strip()
    if "ИТБ" in m or "ИТМ" in m:
        return "Инд. тотал"
    if "ОБЕ ЗАБЬЮТ" in m or m.startswith("ОЗ"):
        return "Обе забьют"
    if "ФОРА" in m or re.match(r"^Ф[12]\b", m):
        return "Фора"
    if re.search(r"\b(1Х|1X|Х2|X2|12)\b", m):
        return "Двойной шанс"
    if re.search(r"\b(П1|П2|НИЧЬЯ)\b", m) or m in ("Х", "X"):
        return "Исход"
    if "ТБ" in m or "ТМ" in m:
        return "Тотал"
    return "Тотал"


def classify_odds_bucket(odds: float) -> str:
    val = float(odds or 0)
    if val < 1.80:
        return "1.60-1.79"
    if val < 2.00:
        return "1.80-1.99"
    return "2.00+"


def load_weights() -> dict:
    if LEARNING_WEIGHTS_FILE.exists():
        try:
            return json.loads(LEARNING_WEIGHTS_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {
        "updated_at": "",
        "min_samples_rule": LEARNING_MIN_SAMPLES,
        "segments": {},
        "paused_until": {},
    }


def save_weights(weights: dict) -> None:
    LEARNING_WEIGHTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    weights["updated_at"] = datetime.now(MSK).strftime("%d.%m.%Y %H:%M МСК")
    LEARNING_WEIGHTS_FILE.write_text(json.dumps(weights, ensure_ascii=False, indent=2), encoding="utf-8")


def load_lessons() -> dict:
    if LESSONS_FILE.exists():
        try:
            return json.loads(LESSONS_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"active_guardrails": [], "structured_bans": [], "post_mortem_log": []}


def save_lessons(lessons: dict) -> None:
    LESSONS_FILE.write_text(json.dumps(lessons, ensure_ascii=False, indent=2), encoding="utf-8")


def _aggregate_group(records: list) -> dict:
    n = len(records)
    stake_sum = 0.0
    pnl_sum = 0.0
    clv_vals = []
    wins, losses = 0, 0

    for p in records:
        st = float(p.get("stake") or FLAT_STAKE)
        odds = float(p.get("odds_open") or p.get("odds") or 1.75)
        stake_sum += st
        if p.get("status") == "WIN":
            pnl_sum += st * (odds - 1.0)
            wins += 1
        elif p.get("status") == "HALF_WIN":
            pnl_sum += 0.5 * st * (odds - 1.0)
            wins += 1
        elif p.get("status") == "LOSS":
            pnl_sum -= st
            losses += 1
        elif p.get("status") == "HALF_LOSS":
            pnl_sum -= 0.5 * st
            losses += 1
        if p.get("clv_pct") is not None:
            clv_vals.append(float(p["clv_pct"]))

    roi_pct = round((pnl_sum / stake_sum) * 100.0, 2) if stake_sum > 0 else 0.0
    avg_clv = round(sum(clv_vals) / len(clv_vals), 2) if clv_vals else None
    return {
        "count": n,
        "wins": wins,
        "losses": losses,
        "roi_pct": roi_pct,
        "avg_clv_pct": avg_clv,
    }


def calibrate_from_history(picks: list) -> dict:
    """
    Runs daily after match settlement:
    groups all settled picks (WIN/LOSS/VOID) by league, market_type, odds_bucket, trigger, and league::market_type.
    Applies weight penalties or temporary pauses ONLY when sample size >= LEARNING_MIN_SAMPLES (15-20 picks).
    """
    settled = [p for p in picks if p.get("status") in ("WIN", "LOSS", "VOID")]
    weights = load_weights()
    today = datetime.now(MSK).date()
    paused_until = {
        k: v for k, v in weights.get("paused_until", {}).items()
        if v >= today.isoformat()
    }

    buckets = {}
    for p in settled:
        league = p.get("league") or "Unknown"
        mtype = p.get("market_type") or classify_market_type(p.get("market", ""))
        obuck = p.get("odds_bucket") or classify_odds_bucket(p.get("odds_open") or p.get("odds") or 1.75)
        keys = [
            f"league::{league}",
            f"market::{mtype}",
            f"odds::{obuck}",
            f"combo::{league}::{mtype}",
        ]
        for trig in (p.get("triggers") or []):
            keys.append(f"trigger::{trig}")
        for k in keys:
            buckets.setdefault(k, []).append(p)

    segments = {}
    for key, rows in buckets.items():
        agg = _aggregate_group(rows)
        n = agg["count"]
        roi = agg["roi_pct"]
        clv = agg["avg_clv_pct"]
        clv_neg = (clv is not None and clv < 0.0)

        status = "NEUTRAL_LEARNING"
        priority_weight = 1.0
        required_edge = MIN_MATH_EDGE_PCT

        if n >= LEARNING_MIN_SAMPLES:
            if roi < 0.0 and clv_neg:
                if n >= LEARNING_PAUSE_SAMPLES and roi <= LEARNING_PAUSE_ROI_PCT and clv <= LEARNING_PAUSE_CLV_PCT:
                    status = "PAUSED"
                    priority_weight = 0.0
                    required_edge = 99.0
                    paused_until.setdefault(key, (today + timedelta(days=LEARNING_PAUSE_DAYS)).isoformat())
                else:
                    status = "PENALIZED"
                    priority_weight = 0.65
                    required_edge = PENALIZED_MATH_EDGE_PCT
            elif roi >= 5.0 and (clv is None or clv >= 0.8):
                status = "VERIFIED_STRONG"
                priority_weight = 1.15
                required_edge = max(1.5, MIN_MATH_EDGE_PCT - 0.3)
            else:
                status = "ACTIVE"

        if key in paused_until and paused_until[key] >= today.isoformat():
            status = "PAUSED"
            priority_weight = 0.0
            required_edge = 99.0

        segments[key] = {
            **agg,
            "status": status,
            "priority_weight": priority_weight,
            "required_edge_pct": required_edge,
        }

    weights["segments"] = segments
    weights["paused_until"] = paused_until
    save_weights(weights)
    log.info("Learning calibration updated across %d settled picks (%d segments).", len(settled), len(segments))
    return weights


def evaluate_segment_policy(league: str, market: str, odds: float, triggers: list = None) -> dict:
    """Returns required_edge_pct, priority_multiplier, and whether segment is paused."""
    weights = load_weights()
    segments = weights.get("segments", {})
    mtype = classify_market_type(market)
    obuck = classify_odds_bucket(odds)

    keys = [
        f"league::{league}",
        f"market::{mtype}",
        f"odds::{obuck}",
        f"combo::{league}::{mtype}",
    ] + [f"trigger::{t}" for t in (triggers or [])]

    req_edge = MIN_MATH_EDGE_PCT
    mult = 1.0
    paused_reasons = []
    for k in keys:
        seg = segments.get(k)
        if not seg:
            continue
        st = seg.get("status", "NEUTRAL_LEARNING")
        if st == "PAUSED":
            paused_reasons.append(f"{k} (ROI {seg.get('roi_pct')}%, CLV {seg.get('avg_clv_pct')}%)")
        if st in ("PENALIZED", "PAUSED"):
            req_edge = max(req_edge, float(seg.get("required_edge_pct", MIN_MATH_EDGE_PCT)))
        mult *= float(seg.get("priority_weight", 1.0))

    return {
        "allowed": len(paused_reasons) == 0,
        "paused_reasons": paused_reasons,
        "required_edge_pct": round(req_edge, 2),
        "priority_multiplier": round(mult, 3),
    }


def check_candidate_against_lessons(candidate: dict, market: str, odds: float, lessons: dict = None) -> tuple:
    """
    Deterministic pre-publication error gate against structured_bans in lessons_hidden.json.
    Returns (is_allowed: bool, rejection_reason: str).
    """
    lessons = lessons if lessons is not None else load_lessons()
    today_iso = datetime.now(MSK).date().isoformat()
    mtype = classify_market_type(market)
    obuck = classify_odds_bucket(odds)
    league = (candidate.get("league") or "").lower()
    teams_blob = f"{candidate.get('home', '')} {candidate.get('away', '')} {candidate.get('match', '')}".lower()

    for ban in lessons.get("structured_bans", []):
        exp = ban.get("expires_at", "")
        if exp and exp < today_iso:
            continue
        b_team = (ban.get("team") or "").strip().lower()
        b_league = (ban.get("league") or "").strip().lower()
        b_market = (ban.get("market_type") or "").strip().upper()
        b_bucket = (ban.get("odds_bucket") or "").strip()

        # Every non-empty field in a structured ban must match to trigger rejection
        checks = []
        if b_team:
            checks.append(b_team in teams_blob)
        if b_league:
            checks.append(b_league == league)
        if b_market:
            checks.append(b_market == mtype)
        if b_bucket:
            checks.append(b_bucket == obuck)
        if checks and all(checks):
            return False, f"Запрет из lessons_hidden: {ban.get('reason', 'системная ошибка')}"

    return True, ""


def compute_boxscore_xg_summary(sport: str, boxscore: dict) -> dict:
    """Computes objective post-match shot-quality xG proxy / shot dominance from ESPN boxscore stats."""
    if not boxscore:
        return {}
    summary = {}
    total_est_xg = 0.0
    total_shots_all = 0
    red_cards = 0
    total_saves = 0

    for team, st in boxscore.items():
        if sport == "Футбол":
            shots = float(st.get("totalShots") or 0)
            sot = float(st.get("shotsOnTarget") or 0)
            rc = int(float(st.get("redCards") or 0))
            saves = int(float(st.get("saves") or 0))
            # Calibrated shot-quality xG proxy (0.31 per SOT + 0.04 per off-target/blocked shot)
            est_xg = round(sot * 0.31 + max(0.0, shots - sot) * 0.04, 2)
            red_cards += rc
            total_saves += saves
            total_est_xg += est_xg
            total_shots_all += int(shots)
            summary[team] = {"shots": int(shots), "sot": int(sot), "est_xg": est_xg, "saves": saves, "red_cards": rc}
        else:
            shots = float(st.get("shotsTotal") or st.get("shots") or 0)
            pim = int(float(st.get("penaltyMinutes") or 0))
            pp_g = int(float(st.get("powerPlayGoals") or 0))
            saves = int(float(st.get("saves") or 0))
            # NHL average shooting pct ~9.8% -> ~0.098 xG per shot + 0.14 per PP goal chance
            est_xg = round(shots * 0.098 + pp_g * 0.18, 2)
            total_saves += saves
            total_est_xg += est_xg
            total_shots_all += int(shots)
            summary[team] = {"shots": int(shots), "est_xg": est_xg, "saves": saves, "pim": pim, "pp_goals": pp_g}

    return {
        "teams": summary,
        "combined_est_xg": round(total_est_xg, 2),
        "combined_shots": total_shots_all,
        "total_saves": total_saves,
        "red_cards": red_cards,
    }
