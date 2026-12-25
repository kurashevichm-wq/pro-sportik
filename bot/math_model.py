# -*- coding: utf-8 -*-
"""
Upgraded Mathematical Handicapping Engine (Upgrades #1 & #2):
1. ZERO Under-bias: removes trimmed_mean completely; uses Exponentially Weighted Moving Average (EWMA)
   with soft outlier capping + empirical Bayes regression to league average.
2. Pinnacle Sharp Line Benchmark: when `pinnacle` is present, strips its vig (no-vig fair probability)
   as the primary truth benchmark and finds >= +3.5% Value at soft EU bookmakers + dropping-odds signal.
3. Fallback for lower leagues without Pinnacle: blends fixed EWMA Poisson + no-vig market median
   with stricter >= +5.5% threshold.
4. Supports ALL markets (totals, spreads, h2h, btts, team_totals, double_chance) in strict 1.65 - 2.40 corridor.
"""
import json
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import espn
import learning_engine
import odds_snapshot
from config import (
    FALLBACK_MIN_EDGE_PCT, MAX_EWMA_EDGE_PCT, MAX_EWMA_EDGE_TOP_PCT, MAX_PINNACLE_EDGE_PCT, MSK,
    ODDS_CANDIDATE_MAX, ODDS_HARD_MIN, PINNACLE_MIN_EDGE_PCT, STATS_CACHE_DIR,
)

log = logging.getLogger("math_model")

DEFAULT_LEAGUE_GOALS = {"Футбол": 2.75, "Хоккей": 6.18}
NHL_AVG_SAVE_PCT = 0.903
MAX_GOALS_FOOTBALL = 11
MAX_GOALS_HOCKEY = 16


def _poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _ewma(values: list, fallback: float, decay: float = 0.78, soft_cap: float = None) -> float:
    """
    Exponentially weighted moving average (recent matches weigh more) with soft single-match cap
    so rare 7:0 blowouts are softened WITHOUT dropping max/min (which caused -18% Under-bias!).
    """
    if not values:
        return fallback
    weighted_sum = 0.0
    weight_total = 0.0
    # values are chronological oldest -> newest
    n = len(values)
    for idx, raw_v in enumerate(values):
        v = float(raw_v)
        if soft_cap is not None and v > soft_cap:
            v = soft_cap + 0.35 * (v - soft_cap)  # soft diminishing cap instead of dropping the game
        w = decay ** (n - 1 - idx)
        weighted_sum += v * w
        weight_total += w
    return weighted_sum / max(1e-9, weight_total)


def no_vig_fair_odds(prices: dict) -> dict:
    """Strips bookmaker margin proportionally from a paired market {label: decimal_odds} -> {label: fair_odds}."""
    valid = {k: float(v) for k, v in (prices or {}).items() if v and float(v) > 1.01}
    if len(valid) < 2:
        return {}
    inv = {k: 1.0 / v for k, v in valid.items()}
    overround = sum(inv.values())
    if overround <= 0:
        return {}
    return {k: round(overround / imp, 3) for k, imp in inv.items()}


def _load_daily_league_cache(espn_path: str) -> dict:
    if not espn_path:
        return {}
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
    avg_match_goals = round(2.0 * (total_gf / max(1.0, total_gp)), 3)
    payload = {"avg_match_goals": avg_match_goals, "teams": rows}
    STATS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return payload


def _team_profile(sport: str, espn_path: str, team_name: str, league_cache: dict) -> dict:
    avg_team_goals = (league_cache.get("avg_match_goals") or DEFAULT_LEAGUE_GOALS[sport]) / 2.0
    teams = league_cache.get("teams") or []
    matched = next((t for t in teams if espn.same_team(t["name"], team_name)), None)
    if not matched or not espn_path:
        return {
            "found": False,
            "gp": 0,
            "home_gf_pg": avg_team_goals * 1.06,
            "home_ga_pg": avg_team_goals * 0.94,
            "away_gf_pg": avg_team_goals * 0.94,
            "away_ga_pg": avg_team_goals * 1.06,
            "ewma_gf_pg": avg_team_goals,
            "ewma_ga_pg": avg_team_goals,
            "save_pct": NHL_AVG_SAVE_PCT,
            "pim_pg": 8.0,
        }

    tid = matched["team_id"]
    today = datetime.now(MSK).date().isoformat()
    tcache_path = STATS_CACHE_DIR / f"team_v2_{espn_path.replace('/', '_')}_{tid}_{today}.json"
    if tcache_path.exists():
        try:
            return json.loads(tcache_path.read_text(encoding="utf-8"))
        except ValueError:
            pass

    gp = max(1.0, matched["gp"])
    s_gf = matched["gf"] / gp
    s_ga = matched["ga"] / gp
    sched = espn.team_recent_schedule(espn_path, tid)
    cap = avg_team_goals * 2.5

    def shrunk_split(vals: list, prior: float, k: float = 4.0) -> float:
        return (sum(vals) + k * prior) / (len(vals) + k)

    h_gf = shrunk_split(sched["home_gf"], s_gf * 1.05)
    h_ga = shrunk_split(sched["home_ga"], s_ga * 0.95)
    a_gf = shrunk_split(sched["away_gf"], s_gf * 0.95)
    a_ga = shrunk_split(sched["away_ga"], s_ga * 1.05)

    ewma_gf = _ewma(sched["recent_gf"], s_gf, decay=0.78, soft_cap=cap)
    ewma_ga = _ewma(sched["recent_ga"], s_ga, decay=0.78, soft_cap=cap)

    nhl_adv = espn.nhl_team_advanced(tid) if (sport == "Хоккей" and espn_path == "hockey/nhl") else {}
    profile = {
        "found": True,
        "team_id": tid,
        "gp": int(gp),
        "home_gf_pg": round(h_gf, 3),
        "home_ga_pg": round(h_ga, 3),
        "away_gf_pg": round(a_gf, 3),
        "away_ga_pg": round(a_ga, 3),
        "ewma_gf_pg": round(ewma_gf, 3),
        "ewma_ga_pg": round(ewma_ga, 3),
        "save_pct": round(nhl_adv.get("save_pct", NHL_AVG_SAVE_PCT), 4),
        "pim_pg": nhl_adv.get("pim_pg", 8.0),
    }
    STATS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tcache_path.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    return profile


def project_lambdas(sport: str, league_avg_total: float, home_p: dict, away_p: dict) -> tuple:
    """EWMA + Home/Away split attack vs defense with empirical Bayes regression to league mean (zero Under-bias)."""
    mu = max(0.8, league_avg_total / 2.0)

    raw_h_att = (0.55 * home_p["home_gf_pg"] + 0.45 * home_p["ewma_gf_pg"]) / mu
    raw_a_def = (0.55 * away_p["away_ga_pg"] + 0.45 * away_p["ewma_ga_pg"]) / mu
    raw_a_att = (0.55 * away_p["away_gf_pg"] + 0.45 * away_p["ewma_gf_pg"]) / mu
    raw_h_def = (0.55 * home_p["home_ga_pg"] + 0.45 * home_p["ewma_ga_pg"]) / mu

    shrink = 0.65 if sport == "Хоккей" else 0.75
    lam_h = mu * (1.0 + shrink * (raw_h_att - 1.0)) * (1.0 + shrink * (raw_a_def - 1.0))
    lam_a = mu * (1.0 + shrink * (raw_a_att - 1.0)) * (1.0 + shrink * (raw_h_def - 1.0))

    if sport == "Хоккей":
        # Light marginal goalie & penalty adjustment
        lam_h -= (away_p["save_pct"] - NHL_AVG_SAVE_PCT) * 5.0
        lam_a -= (home_p["save_pct"] - NHL_AVG_SAVE_PCT) * 5.0
        lam_h = max(1.75, min(4.45, lam_h))
        lam_a = max(1.65, min(4.30, lam_a))
    else:
        lam_h = max(0.50, min(3.45, lam_h))
        lam_a = max(0.40, min(3.20, lam_a))

    return round(lam_h, 3), round(lam_a, 3)


def score_matrix(sport: str, lam_h: float, lam_a: float) -> list:
    """Returns 2D matrix P(home=i, away=j) with Dixon-Coles low-score adjustment for football."""
    max_g = MAX_GOALS_HOCKEY if sport == "Хоккей" else MAX_GOALS_FOOTBALL
    p_h = [_poisson_pmf(i, lam_h) for i in range(max_g + 1)]
    p_a = [_poisson_pmf(j, lam_a) for j in range(max_g + 1)]
    rho = -0.05 if sport == "Футбол" else 0.0

    mat = []
    total = 0.0
    for i in range(max_g + 1):
        row = []
        for j in range(max_g + 1):
            p = p_h[i] * p_a[j]
            if sport == "Футбол":
                if i == 0 and j == 0:
                    p *= max(0.5, 1.0 - lam_h * lam_a * rho)
                elif i == 0 and j == 1:
                    p *= max(0.5, 1.0 + lam_h * rho)
                elif i == 1 and j == 0:
                    p *= max(0.5, 1.0 + lam_a * rho)
                elif i == 1 and j == 1:
                    p *= max(0.5, 1.0 - rho)
            row.append(p)
            total += p
        mat.append(row)

    inv = 1.0 / (total or 1.0)
    return [[v * inv for v in row] for row in mat]


def poisson_fair_odds_for_label(mat: list, label: str, sport: str, time_scope: str) -> float:
    """Computes exact Poisson fair decimal odds (with push refund) for ANY market label."""
    n = len(mat)
    p_win = p_push = p_loss = 0.0

    def add_line(val: float, line: float, side: str, p: float):
        nonlocal p_win, p_push, p_loss
        if abs(val - line) < 1e-9:
            p_push += p
        elif (side == "OVER" and val > line) or (side == "UNDER" and val < line):
            p_win += p
        else:
            p_loss += p

    up = label.upper()
    m_it = re.search(r"(ИТБ|ИТМ)\s*(1|2)\s*\(([0-9.]+)\)", up)
    m_tot = re.search(r"(ТБ|ТМ)\s*\(([0-9.]+)\)", up)
    m_sp = re.search(r"Ф(1|2)\s*\(([+-]?[0-9.]+)\)", up)

    for i in range(n):
        for j in range(n):
            p = mat[i][j]
            hi, aj = i, j
            # For incl_ot hockey, a regulation tie adds 1 OT/SO goal split 50/50
            if sport == "Хоккей" and time_scope == "incl_ot" and i == j:
                branches = [(i + 1, j, p * 0.5), (i, j + 1, p * 0.5)]
            else:
                branches = [(hi, aj, p)]

            for bh, ba, bp in branches:
                if "ОБЕ ЗАБЬЮТ" in up:
                    both = (bh > 0 and ba > 0)
                    want_yes = "ДА" in up and "НЕТ" not in up
                    if both == want_yes:
                        p_win += bp
                    else:
                        p_loss += bp
                elif m_it:
                    side = "OVER" if m_it.group(1) == "ИТБ" else "UNDER"
                    val = float(bh if m_it.group(2) == "1" else ba)
                    add_line(val, float(m_it.group(3)), side, bp)
                elif m_tot:
                    side = "OVER" if m_tot.group(1) == "ТБ" else "UNDER"
                    add_line(float(bh + ba), float(m_tot.group(2)), side, bp)
                elif m_sp:
                    diff = float(bh - ba) if m_sp.group(1) == "1" else float(ba - bh)
                    hcp = float(m_sp.group(2))
                    adj = diff + hcp
                    if abs(adj) < 1e-9:
                        p_push += bp
                    elif adj > 0:
                        p_win += bp
                    else:
                        p_loss += bp
                elif up == "1Х":
                    p_win += bp if bh >= ba else 0.0
                    p_loss += bp if bh < ba else 0.0
                elif up == "Х2":
                    p_win += bp if ba >= bh else 0.0
                    p_loss += bp if ba < bh else 0.0
                elif up == "12":
                    p_win += bp if bh != ba else 0.0
                    p_loss += bp if bh == ba else 0.0
                elif up == "П1":
                    p_win += bp if bh > ba else 0.0
                    p_loss += bp if bh <= ba else 0.0
                elif up == "П2":
                    p_win += bp if ba > bh else 0.0
                    p_loss += bp if ba <= bh else 0.0
                elif up == "Х":
                    p_win += bp if bh == ba else 0.0
                    p_loss += bp if bh != ba else 0.0

    decided = p_win + p_loss
    if p_win <= 0.02 or decided <= 0.02:
        return 0.0
    # Conditional win probability excluding pushes (e.g. DNB / Spread 0.0: P(win) / (P(win) + P(loss)))
    p_win_cond = p_win / decided
    return round(1.0 / p_win_cond, 3)


def _early_snapshot_odds(event_id: str, group_key: str, label: str, prev_snaps: list):
    for snap in prev_snaps:
        for ev in snap.get("events", []):
            if ev.get("event_id") == event_id:
                grp = (ev.get("market_groups") or {}).get(group_key) or {}
                med = (grp.get("soft_median") or {}).get(label) or (grp.get("pinnacle") or {}).get(label)
                if med:
                    return float(med)
    return None


def evaluate_event_markets(ev: dict, mat: list, lessons: dict, prev_snaps: list) -> dict:
    """
    Scores ALL markets of an event (totals, spreads, h2h, btts, team_totals, double_chance):
      - Primary benchmark: Pinnacle no-vig fair odds (requires Value >= +3.5% at soft EU bookmakers)
      - Fallback without Pinnacle: 50% EWMA Poisson + 50% no-vig EU median (requires stricter >= +5.5%)
      - Strict corridor: 1.65 <= book_odds <= 2.40
    """
    results = {}
    market_groups = ev.get("market_groups") or {}
    # If Pinnacle covers this match (e.g. EPL/top leagues), forbid falling back to EWMA on exotic lines lacking Pinnacle
    event_has_pinnacle = any(bool(g.get("pinnacle")) for g in market_groups.values())
    is_top_tier = ev.get("tier") == "top"

    for gkey, grp in market_groups.items():
        pin_fair = no_vig_fair_odds(grp.get("pinnacle") or {})
        med_fair = no_vig_fair_odds(grp.get("soft_median") or {})
        soft_best = grp.get("soft_best") or {}
        soft_books = grp.get("soft_books") or {}
        soft_med = grp.get("soft_median") or {}
        pin_raw = grp.get("pinnacle") or {}

        for label, b_odds in soft_best.items():
            b_odds = float(b_odds)
            if not (ODDS_HARD_MIN <= b_odds <= ODDS_CANDIDATE_MAX):
                continue

            has_pinnacle = label in pin_fair and pin_fair[label] > 1.01
            p_fair_poisson = poisson_fair_odds_for_label(mat, label, ev["sport"], ev["time_scope"]) if mat else 0.0

            if has_pinnacle:
                fair_odds = pin_fair[label]
                sharp_odds = pin_raw.get(label)
                min_edge = PINNACLE_MIN_EDGE_PCT
                source_tag = "pinnacle_no_vig"
            else:
                if event_has_pinnacle or is_top_tier:
                    continue
                # Blend EWMA Poisson with no-vig market median (only when Pinnacle is absent from the match)
                m_f = med_fair.get(label, 0.0)
                if p_fair_poisson > 1.01 and m_f > 1.01:
                    fair_odds = round(1.0 / (0.50 * (1.0 / p_fair_poisson) + 0.50 * (1.0 / m_f)), 3)
                elif p_fair_poisson > 1.01:
                    fair_odds = p_fair_poisson
                else:
                    continue
                sharp_odds = None
                min_edge = FALLBACK_MIN_EDGE_PCT
                source_tag = "ewma_poisson_market_blend"

            if b_odds <= fair_odds:
                continue

            edge_pct = round(((b_odds / fair_odds) - 1.0) * 100.0, 2)

            # Hard anomaly guard for BOTH Pinnacle (> +10%) and EWMA (> +14% lower / > +10% top)
            if has_pinnacle and edge_pct > MAX_PINNACLE_EDGE_PCT:
                log.info(
                    "Anomaly filter rejected %s %s: soft %.2f (%s) vs Pinnacle fair %.2f (edge +%.1f%% > %.1f%%)",
                    ev["home"], label, b_odds, soft_books.get(label, "?"), fair_odds, edge_pct, MAX_PINNACLE_EDGE_PCT,
                )
                continue
            if not has_pinnacle:
                ewma_cap = MAX_EWMA_EDGE_TOP_PCT if is_top_tier else MAX_EWMA_EDGE_PCT
                if edge_pct > ewma_cap:
                    log.info(
                        "EWMA anomaly filter rejected %s %s: soft %.2f (%s) vs EWMA fair %.2f (edge +%.1f%% > %.1f%%)",
                        ev["home"], label, b_odds, soft_books.get(label, "?"), fair_odds, edge_pct, ewma_cap,
                    )
                    continue

            # Dropping-odds line-movement bonus if earlier snapshot exists
            early_o = _early_snapshot_odds(ev["event_id"], gkey, label, prev_snaps)
            cur_med = float(soft_med.get(label) or b_odds)
            drop_pct = round(((early_o / cur_med) - 1.0) * 100.0, 2) if (early_o and cur_med > 1.0) else 0.0
            effective_edge = edge_pct + (min(2.0, drop_pct * 0.4) if drop_pct >= 2.0 else 0.0)

            triggers = [source_tag]
            if drop_pct >= 2.5:
                triggers.append("dropping_odds")

            policy = learning_engine.evaluate_segment_policy(ev["league"], label, b_odds, triggers)
            if not policy["allowed"]:
                continue

            req_edge = max(min_edge, policy["required_edge_pct"])
            if effective_edge < req_edge:
                continue

            ok_ban, _ = learning_engine.check_candidate_against_lessons(ev, label, b_odds, lessons)
            if not ok_ban:
                continue

            mtype = learning_engine.classify_market_type(label)
            # Slight priority boost to non-total statistical/handicap/BTTS/IT markets so bot diversifies nicely
            div_mult = 1.08 if mtype in ("Обе забьют", "Инд. тотал", "Фора", "Двойной шанс") else 1.0
            weighted_score = round(effective_edge * policy["priority_multiplier"] * div_mult, 2)

            results[label] = {
                "market": label,
                "market_key": grp["market_key"],
                "market_type": mtype,
                "book_odds": round(b_odds, 2),
                "bookmaker": soft_books.get(label, "EU consensus"),
                "fair_odds": round(fair_odds, 2),
                "sharp_odds": round(float(sharp_odds), 2) if sharp_odds else None,
                "poisson_fair": round(p_fair_poisson, 2) if p_fair_poisson else None,
                "effective_prob": round(1.0 / fair_odds, 4),
                "edge_pct": edge_pct,
                "drop_pct": drop_pct,
                "source": source_tag,
                "triggers": triggers,
                "required_edge_pct": req_edge,
                "priority_multiplier": policy["priority_multiplier"],
                "weighted_score": weighted_score,
            }
    return results


def build_value_shortlist(events: list, lessons: dict, max_items: int = 8, dry_run: bool = False) -> tuple:
    """
    Two-stage mathematical shortlist builder:
      1) Evaluates Stage 1 markets (h2h, spreads, totals) using Pinnacle No-Vig + fixed EWMA Poisson.
      2) Picks top 2-3 most promising matches and triggers Stage 2 extended markets
         (btts, team_totals, double_chance for football; team_totals for hockey) within 14-credit budget.
      3) Re-evaluates all markets and returns (shortlist, stage2_credits_spent).
    """
    league_caches = {}
    needed_teams = []
    for ev in events:
        ep = ev.get("espn_path") or ""
        if ep and ep not in league_caches:
            league_caches[ep] = _load_daily_league_cache(ep)
        if ep:
            needed_teams.append((ev["sport"], ep, ev["home"]))
            needed_teams.append((ev["sport"], ep, ev["away"]))

    unique_teams = list(set(needed_teams))
    profile_map = {}
    if unique_teams:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {
                pool.submit(_team_profile, sp, ep, tm, league_caches.get(ep, {})): (ep, tm)
                for sp, ep, tm in unique_teams
            }
            for fut, key in futs.items():
                profile_map[key] = fut.result()

    prev_snaps = odds_snapshot.recent_snapshots(days=2)
    # Exclude today's snapshot from early-line comparison
    today_iso = datetime.now(MSK).date().isoformat()
    prev_snaps = [s for s in prev_snaps if s.get("date") != today_iso]

    event_mats = {}
    prelim = []
    for ev in events:
        ep = ev.get("espn_path") or ""
        lcache = league_caches.get(ep, {})
        lavg = lcache.get("avg_match_goals") or DEFAULT_LEAGUE_GOALS.get(ev["sport"], 2.75)
        hp = profile_map.get((ep, ev["home"])) or _team_profile(ev["sport"], "", ev["home"], {})
        ap = profile_map.get((ep, ev["away"])) or _team_profile(ev["sport"], "", ev["away"], {})
        lh, la = project_lambdas(ev["sport"], lavg, hp, ap)
        mat = score_matrix(ev["sport"], lh, la)
        event_mats[ev["event_id"]] = (mat, lavg, lh, la, hp, ap)

        scored = evaluate_event_markets(ev, mat, lessons, prev_snaps)
        best_sc = max((m["weighted_score"] for m in scored.values()), default=-1.0)
        # Also rank matches that have Pinnacle coverage so Stage 2 can inspect BTTS/Team Totals on sharp matches
        has_pin = any(bool(g.get("pinnacle")) for g in (ev.get("market_groups") or {}).values())
        prelim.append((ev, scored, best_sc, has_pin))

    # Stage 2: fetch extended markets (btts, team_totals, double_chance) for top 2 promising matches
    prelim.sort(key=lambda x: (x[2], 1 if x[3] else 0), reverse=True)
    stage2_targets = [x[0] for x in prelim[:2]]
    stage2_credits = odds_snapshot.fetch_stage2_extended_markets(stage2_targets, dry_run=dry_run) if stage2_targets else 0

    # Re-score with extended markets included
    value_matches = []
    for ev, _, _, _ in prelim:
        mat, lavg, lh, la, hp, ap = event_mats[ev["event_id"]]
        scored = evaluate_event_markets(ev, mat, lessons, prev_snaps)
        if not scored:
            continue
        best_sc = max(m["weighted_score"] for m in scored.values())
        value_matches.append({
            **ev,
            "math_markets": scored,
            "math_summary": {
                "league_avg_goals": lavg,
                "expected_home": lh,
                "expected_away": la,
                "expected_total": round(lh + la, 2),
                "home_ewma_gf": hp["ewma_gf_pg"],
                "away_ewma_gf": ap["ewma_gf_pg"],
                "home_save_pct": hp.get("save_pct"),
                "away_save_pct": ap.get("save_pct"),
            },
            "best_value_score": best_sc,
        })

    value_matches.sort(key=lambda x: x["best_value_score"], reverse=True)
    log.info("Math + Pinnacle filter: %d/%d matches passed value criteria (Stage 2 credits=%d).",
             len(value_matches), len(events), stage2_credits)
    return value_matches[:max_items], stage2_credits
