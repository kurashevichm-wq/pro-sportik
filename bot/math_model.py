# -*- coding: utf-8 -*-
"""
Mathematical Handicapping Engine (Requirement #1):
Calculates baseline probabilities, expected goals/pucks (Poisson + Dixon-Coles + J.R. Miller trimmed form +
Home/Away splits + shot-quality xG proxy / NHL goalie savePct), fair odds (with exact push-refund math),
and pre-filters ONLY genuine +EV markets before Gemini Thinking ever sees the shortlist.
"""
import json
import logging
import math
import re
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import espn
import learning_engine
from config import (
    MIN_MATH_EDGE_PCT, MSK, ODDS_CANDIDATE_MAX, ODDS_HARD_MIN, ODDS_WORKING_MIN, STATS_CACHE_DIR,
)

log = logging.getLogger("math_model")

DEFAULT_LEAGUE_GOALS = {
    "Футбол": 2.72,
    "Хоккей": 6.18,
}
NHL_AVG_SAVE_PCT = 0.903
MAX_POISSON_GOALS_FOOTBALL = 12
MAX_POISSON_GOALS_HOCKEY = 17


def _poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _trimmed_mean(values: list, fallback: float) -> float:
    """J.R. Miller rule: drop single highest & lowest outlier blowouts when 4+ games exist."""
    if not values:
        return fallback
    if len(values) >= 4:
        s = sorted(values)
        core = s[1:-1]
        return sum(core) / len(core)
    return sum(values) / len(values)


def _load_daily_league_cache(espn_path: str) -> dict:
    today = datetime.now(MSK).date().isoformat()
    cpath = STATS_CACHE_DIR / f"{espn_path.replace('/', '_')}_{today}.json"
    if cpath.exists():
        try:
            return json.loads(cpath.read_text(encoding="utf-8"))
        except ValueError:
            pass
    rows = espn.league_standings(espn_path)
    if not rows:
        return {}
    total_gp = sum(r["gp"] for r in rows)
    total_gf = sum(r["gf"] for r in rows)
    # Each game contributes 2 team-games, so average total goals per match = 2 * (total_gf / total_gp)
    avg_match_goals = round(2.0 * (total_gf / max(1.0, total_gp)), 3)
    payload = {"avg_match_goals": avg_match_goals, "teams": rows}
    STATS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return payload


def _team_profile(sport: str, espn_path: str, team_name: str, league_cache: dict) -> dict:
    avg_team_goals = (league_cache.get("avg_match_goals") or DEFAULT_LEAGUE_GOALS[sport]) / 2.0
    teams = league_cache.get("teams") or []
    matched = next((t for t in teams if espn.same_team(t["name"], team_name)), None)
    if not matched:
        return {
            "found": False,
            "gp": 0,
            "season_gf_pg": avg_team_goals,
            "season_ga_pg": avg_team_goals,
            "home_gf_pg": avg_team_goals * 1.06,
            "home_ga_pg": avg_team_goals * 0.94,
            "away_gf_pg": avg_team_goals * 0.94,
            "away_ga_pg": avg_team_goals * 1.06,
            "trimmed_gf_pg": avg_team_goals,
            "trimmed_ga_pg": avg_team_goals,
            "xg_for_proxy": avg_team_goals,
            "xg_ag_proxy": avg_team_goals,
            "save_pct": NHL_AVG_SAVE_PCT,
            "shots_against_pg": 29.5,
            "pim_pg": 8.0,
        }

    tid = matched["team_id"]
    today = datetime.now(MSK).date().isoformat()
    tcache_path = STATS_CACHE_DIR / f"team_{espn_path.replace('/', '_')}_{tid}_{today}.json"
    if tcache_path.exists():
        try:
            return json.loads(tcache_path.read_text(encoding="utf-8"))
        except ValueError:
            pass

    gp = max(1.0, matched["gp"])
    s_gf = matched["gf"] / gp
    s_ga = matched["ga"] / gp
    sched = espn.team_recent_schedule(espn_path, tid)

    # Shrink splits toward overall team rate when sample < 5 games (early-season safety)
    def shrunk_rate(vals: list, prior: float, k: float = 4.0) -> float:
        return (sum(vals) + k * prior) / (len(vals) + k)

    h_gf = shrunk_rate(sched["home_gf"], s_gf * 1.05)
    h_ga = shrunk_rate(sched["home_ga"], s_ga * 0.95)
    a_gf = shrunk_rate(sched["away_gf"], s_gf * 0.95)
    a_ga = shrunk_rate(sched["away_ga"], s_ga * 1.05)

    trim_gf = _trimmed_mean(sched["recent_gf"], s_gf)
    trim_ga = _trimmed_mean(sched["recent_ga"], s_ga)

    # Process / xG proxy from recent completed boxscores (shots & shots on target)
    xg_for_list, xg_ag_list = [], []
    for eid in sched.get("recent_event_ids", [])[-2:]:
        bs = espn.summary_stats(espn_path, eid)
        if len(bs) == 2:
            for b_team, st in bs.items():
                if sport == "Футбол":
                    sh = float(st.get("totalShots") or 0)
                    sot = float(st.get("shotsOnTarget") or 0)
                    est = sot * 0.31 + max(0.0, sh - sot) * 0.04
                else:
                    sh = float(st.get("shotsTotal") or st.get("shots") or 0)
                    pp = float(st.get("powerPlayGoals") or 0)
                    est = sh * 0.097 + pp * 0.16
                if espn.same_team(b_team, team_name):
                    xg_for_list.append(est)
                else:
                    xg_ag_list.append(est)

    xg_for = statistics.mean(xg_for_list) if xg_for_list else trim_gf
    xg_ag = statistics.mean(xg_ag_list) if xg_ag_list else trim_ga

    nhl_adv = espn.nhl_team_advanced(tid) if sport == "Хоккей" else {}
    profile = {
        "found": True,
        "team_id": tid,
        "gp": int(gp),
        "season_gf_pg": round(s_gf, 3),
        "season_ga_pg": round(s_ga, 3),
        "home_gf_pg": round(h_gf, 3),
        "home_ga_pg": round(h_ga, 3),
        "away_gf_pg": round(a_gf, 3),
        "away_ga_pg": round(a_ga, 3),
        "trimmed_gf_pg": round(trim_gf, 3),
        "trimmed_ga_pg": round(trim_ga, 3),
        "xg_for_proxy": round(xg_for, 3),
        "xg_ag_proxy": round(xg_ag, 3),
        "save_pct": round(nhl_adv.get("save_pct", NHL_AVG_SAVE_PCT), 4),
        "shots_against_pg": nhl_adv.get("shots_against_pg", 29.5),
        "pim_pg": nhl_adv.get("pim_pg", 8.0),
    }
    STATS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tcache_path.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    return profile


def project_lambdas(sport: str, league_avg_total: float, home_prof: dict, away_prof: dict) -> tuple:
    """
    Calculates expected goals/pucks (lambda_home, lambda_away) combining:
      50% real Home/Away split attack vs opponent defense relative to league mean,
      30% J.R. Miller trimmed recent form (without outlier blowouts),
      20% underlying shot-quality xG proxy (+ NHL goalie save% & penalty-discipline adjustment).
    """
    mu = max(0.8, league_avg_total / 2.0)

    raw_home_att = (0.50 * home_prof["home_gf_pg"] + 0.30 * home_prof["trimmed_gf_pg"] + 0.20 * home_prof["xg_for_proxy"]) / mu
    raw_away_def = (0.50 * away_prof["away_ga_pg"] + 0.30 * away_prof["trimmed_ga_pg"] + 0.20 * away_prof["xg_ag_proxy"]) / mu

    raw_away_att = (0.50 * away_prof["away_gf_pg"] + 0.30 * away_prof["trimmed_gf_pg"] + 0.20 * away_prof["xg_for_proxy"]) / mu
    raw_home_def = (0.50 * home_prof["home_ga_pg"] + 0.30 * home_prof["trimmed_ga_pg"] + 0.20 * home_prof["xg_ag_proxy"]) / mu

    # Empirical Bayes shrinkage toward league mean (Nate Silver: prevents overreacting to 15-30 game noise)
    shrink = 0.62 if sport == "Хоккей" else 0.72
    home_att = 1.0 + shrink * (raw_home_att - 1.0)
    away_def = 1.0 + shrink * (raw_away_def - 1.0)
    away_att = 1.0 + shrink * (raw_away_att - 1.0)
    home_def = 1.0 + shrink * (raw_home_def - 1.0)

    lam_home = mu * home_att * away_def
    lam_away = mu * away_att * home_def

    if sport == "Хоккей":
        # Light marginal goalie & special-teams tweak (season GA already reflects baseline save%, avoid double-counting)
        away_goalie_delta = (away_prof["save_pct"] - NHL_AVG_SAVE_PCT) * 6.0
        home_goalie_delta = (home_prof["save_pct"] - NHL_AVG_SAVE_PCT) * 6.0
        pim_boost_home = max(-0.08, min(0.10, (away_prof["pim_pg"] - 8.5) * 0.02))
        pim_boost_away = max(-0.08, min(0.10, (home_prof["pim_pg"] - 8.5) * 0.02))
        # Regulate for 60-min base since total_distribution adds +1 puck on tied regulation (i == j)
        reg_scale = max(0.88, (league_avg_total - 0.23) / max(1.0, league_avg_total))
        lam_home = max(1.65, min(4.30, lam_home * reg_scale - away_goalie_delta + pim_boost_home))
        lam_away = max(1.55, min(4.15, lam_away * reg_scale - home_goalie_delta + pim_boost_away))
    else:
        lam_home = max(0.45, min(3.40, lam_home))
        lam_away = max(0.35, min(3.15, lam_away))

    return round(lam_home, 3), round(lam_away, 3)


def total_distribution(sport: str, lam_home: float, lam_away: float) -> dict:
    """Returns exact discrete distribution P(Total = T) with Dixon-Coles (football) and OT/SO puck (hockey)."""
    max_g = MAX_POISSON_GOALS_HOCKEY if sport == "Хоккей" else MAX_POISSON_GOALS_FOOTBALL
    p_h = [_poisson_pmf(i, lam_home) for i in range(max_g + 1)]
    p_a = [_poisson_pmf(j, lam_away) for j in range(max_g + 1)]

    dist = {}
    rho = -0.06 if sport == "Футбол" else 0.0

    for i in range(max_g + 1):
        for j in range(max_g + 1):
            p = p_h[i] * p_a[j]
            if sport == "Футбол":
                if i == 0 and j == 0:
                    p *= max(0.5, 1.0 - lam_home * lam_away * rho)
                elif i == 0 and j == 1:
                    p *= max(0.5, 1.0 + lam_home * rho)
                elif i == 1 and j == 0:
                    p *= max(0.5, 1.0 + lam_away * rho)
                elif i == 1 and j == 1:
                    p *= max(0.5, 1.0 - rho)
            if sport == "Хоккей" and i == j:
                # NHL full-time totals include OT/shootout winner (+1 goal whenever regulation ends tied!)
                tot = i + j + 1
            else:
                tot = i + j
            dist[tot] = dist.get(tot, 0.0) + p

    norm = sum(dist.values()) or 1.0
    return {k: v / norm for k, v in dist.items()}


def price_total_market(dist: dict, market_label: str, book_odds: float) -> dict:
    """Computes exact P_win, P_push, P_loss, fair_odds (with push refund), and mathematical edge %."""
    m = re.search(r"(ТБ|ТМ)\s*\(?([0-9]+(?:\.[0-9]+)?)\)?", market_label)
    if not m:
        return {}
    side, line = m.group(1), float(m.group(2))
    frac = round(line - int(line), 2)

    def single_line_probs(ln: float) -> tuple:
        p_win, p_push, p_loss = 0.0, 0.0, 0.0
        for tot, prob in dist.items():
            if abs(tot - ln) < 1e-9:
                p_push += prob
            elif (side == "ТБ" and tot > ln) or (side == "ТМ" and tot < ln):
                p_win += prob
            else:
                p_loss += prob
        return p_win, p_push, p_loss

    if frac in (0.25, 0.75):
        w1, u1, l1 = single_line_probs(line - 0.25)
        w2, u2, l2 = single_line_probs(line + 0.25)
        p_win, p_push, p_loss = 0.5 * (w1 + w2), 0.5 * (u1 + u2), 0.5 * (l1 + l2)
    else:
        p_win, p_push, p_loss = single_line_probs(line)

    if p_win <= 0.02:
        return {}

    # Exact fair decimal odds accounting for push refund: E[profit] = p_win*(K-1) - p_loss = 0 => K_fair = 1 + p_loss/p_win
    fair_odds = 1.0 + (p_loss / p_win)
    non_push = max(1e-6, 1.0 - p_push)
    ev_per_unit_resolved = (p_win * (book_odds - 1.0) - p_loss) / non_push
    edge_pct = ev_per_unit_resolved * 100.0
    effective_win_prob = 1.0 / fair_odds

    return {
        "market": market_label,
        "book_odds": round(book_odds, 2),
        "fair_odds": round(fair_odds, 2),
        "p_win": round(p_win, 4),
        "p_push": round(p_push, 4),
        "effective_prob": round(effective_win_prob, 4),
        "edge_pct": round(edge_pct, 2),
    }


def _derive_triggers(sport: str, market_label: str, lam_total: float, league_avg: float, home_p: dict, away_p: dict) -> list:
    triggers = ["poisson_value"]
    side = "ТБ" if "ТБ" in market_label else "ТМ"
    if side == "ТБ" and lam_total >= league_avg * 1.07:
        triggers.append("high_pace_over")
    if side == "ТМ" and lam_total <= league_avg * 0.94:
        triggers.append("low_tempo_under")
    if sport == "Хоккей":
        if home_p["save_pct"] >= 0.910 and away_p["save_pct"] >= 0.910 and side == "ТМ":
            triggers.append("strong_goalies_under")
        elif (home_p["save_pct"] <= 0.893 or away_p["save_pct"] <= 0.893) and side == "ТБ":
            triggers.append("weak_goalie_over")
    else:
        comb_xg = home_p["xg_for_proxy"] + away_p["xg_for_proxy"]
        if side == "ТБ" and comb_xg >= 2.95:
            triggers.append("high_xg_pressure")
        elif side == "ТМ" and comb_xg <= 2.25:
            triggers.append("low_xg_suppression")
    return triggers


def build_value_shortlist(events: list, lessons: dict, max_items: int = 8) -> list:
    """
    Evaluates all snapshot matches mathematically:
    1) Computes team stats + Poisson distribution + exact fair_odds.
    2) Keeps ONLY markets where book_odds > fair_odds AND edge_pct >= calibrated required_edge_pct
       AND candidate does not violate structured_bans or PAUSED segments!
    3) Ranks by calibrated value score so Gemini Thinking receives strictly proven +EV matches.
    """
    league_caches = {}
    espn_day_cache = {}
    value_matches = []

    # Pre-warm league standings & all team profiles in parallel (8 threads -> ~4s instead of 120s)
    needed_teams = []
    for ev in events:
        path = ev["espn_path"]
        if path not in league_caches:
            league_caches[path] = _load_daily_league_cache(path)
        needed_teams.append((ev["sport"], path, ev["home"]))
        needed_teams.append((ev["sport"], path, ev["away"]))

    unique_teams = list({(sp, pt, tm) for sp, pt, tm in needed_teams})
    profile_map = {}
    if unique_teams:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {
                pool.submit(_team_profile, sp, pt, tm, league_caches[pt]): (pt, tm)
                for sp, pt, tm in unique_teams
            }
            for fut, key in futs.items():
                profile_map[key] = fut.result()

    for ev in events:
        viable_raw = {
            k: float(v) for k, v in (ev.get("totals") or {}).items()
            if ODDS_HARD_MIN <= float(v) <= ODDS_CANDIDATE_MAX
        }
        if not viable_raw:
            continue

        path = ev["espn_path"]
        lcache = league_caches[path]
        league_avg = lcache.get("avg_match_goals") or DEFAULT_LEAGUE_GOALS.get(ev["sport"], 2.75)

        home_prof = profile_map[(path, ev["home"])]
        away_prof = profile_map[(path, ev["away"])]
        lam_h, lam_a = project_lambdas(ev["sport"], league_avg, home_prof, away_prof)
        lam_tot = round(lam_h + lam_a, 2)
        dist = total_distribution(ev["sport"], lam_h, lam_a)

        value_options = {}
        best_score = -999.0

        for m_label, b_odds in viable_raw.items():
            # Enforce working minimum >= 1.70 unless edge is exceptionally strong (>= 6.5%) for 1.60..1.69
            priced = price_total_market(dist, m_label, b_odds)
            if not priced or b_odds <= priced["fair_odds"]:
                continue

            triggers = _derive_triggers(ev["sport"], m_label, lam_tot, league_avg, home_prof, away_prof)
            policy = learning_engine.evaluate_segment_policy(ev["league"], m_label, b_odds, triggers)
            if not policy["allowed"]:
                continue

            min_req = policy["required_edge_pct"]
            if b_odds < ODDS_WORKING_MIN:
                min_req = max(min_req, 6.5)

            if priced["edge_pct"] < min_req:
                continue

            ok_lessons, _ = learning_engine.check_candidate_against_lessons(ev, m_label, b_odds, lessons)
            if not ok_lessons:
                continue

            weighted_score = round(priced["edge_pct"] * policy["priority_multiplier"], 2)
            value_options[m_label] = {
                **priced,
                "triggers": triggers,
                "required_edge_pct": min_req,
                "priority_multiplier": policy["priority_multiplier"],
                "weighted_score": weighted_score,
            }
            if weighted_score > best_score:
                best_score = weighted_score

        if not value_options:
            continue

        start_utc = datetime.fromisoformat(ev["commence_utc"])
        ck = (path, start_utc.strftime("%Y%m%d"))
        if ck not in espn_day_cache:
            espn_day_cache[ck] = espn.events_around(path, start_utc, 0, 0)
        m_espn = espn.find_event(espn_day_cache[ck], ev["home"], ev["away"], start_utc) or {}

        value_matches.append({
            **ev,
            "viable_totals": {k: v["book_odds"] for k, v in value_options.items()},
            "math_markets": value_options,
            "math_summary": {
                "league_avg_goals": league_avg,
                "expected_home": lam_h,
                "expected_away": lam_a,
                "expected_total": lam_tot,
                "home_stats": home_prof,
                "away_stats": away_prof,
            },
            "best_value_score": best_score,
            "home_record": m_espn.get("home_record", ""),
            "away_record": m_espn.get("away_record", ""),
            "home_form": m_espn.get("home_form", ""),
            "away_form": m_espn.get("away_form", ""),
            "venue_city": m_espn.get("venue_city", ""),
        })

    value_matches.sort(key=lambda x: x["best_value_score"], reverse=True)
    log.info("Mathematical Poisson filter: %d/%d events have verified +EV over fair odds.", len(value_matches), len(events))
    return value_matches[:max_items]
