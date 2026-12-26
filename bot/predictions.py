# -*- coding: utf-8 -*-
"""
Daily 0–2 predictions & self-learning settlement pipeline (Upgrades #1–#7):
  1) Dynamic discovery of ALL active football/hockey leagues + strict 14-credit daily cap.
  2) Pinnacle No-Vig sharp benchmark + fixed EWMA Poisson (zero Under-bias) across ALL markets
     (totals, spreads, h2h, btts, team_totals, double_chance) in strict 1.65 – 2.40 corridor.
  3) Off-table factor scan («Фактор вне таблицы» + weather + starting goalie/injury RSS).
  4) Gemini (Thinking + Google Search Grounding) acts as a strict VETO auditor (0 bets allowed!).
  5) Mandatory pre-publication gate against lessons_hidden.json.
  6) Unified settlement.py grading (regular_time vs incl_ot, WIN/LOSS/VOID/HALF_WIN/HALF_LOSS,
     Gemini Search fallback for lower leagues) + CLV/xG post-mortem + learning_engine calibration.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import clv_tracker
import espn
import factor_scan
import learning_engine
import math_model
import odds_snapshot
import settlement
from config import (
    BACKUP_KEEP_FILES, BACKUPS_DIR, DOCS_DIR, FLAT_STAKE, LOGO_CANDIDATES, MSK, ODDS_CANDIDATE_MAX,
    ODDS_HARD_MIN, OUT_DIR, OWNER_RULES_FILE, PICKS_PER_DAY, ROOT, RULES_FILE, SHORTLIST_SIZE,
    SITE_DATA_FILE, STARTING_BANK,
)
from gemini_client import GeminiError, call_json
from telegram_client import esc

log = logging.getLogger("predictions")

SCOPE_LABELS = {
    "regular_time": "Основное время",
    "incl_ot": "С учётом ОТ и буллитов",
}


def load_site_data() -> dict:
    if SITE_DATA_FILE.exists():
        return json.loads(SITE_DATA_FILE.read_text(encoding="utf-8"))
    return {
        "starting_bank": STARTING_BANK,
        "flat_stake": FLAT_STAKE,
        "channel_url": "https://t.me/pro_sportik_ai",
        "updated_at": "",
        "picks": [],
    }


def _atomic_write_text(path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _backup_site_data(raw_json: str) -> None:
    """Writes daily backup to data/backups/data_YYYY-MM-DD.json and keeps last 7 copies."""
    try:
        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        day_iso = datetime.now(MSK).date().isoformat()
        bpath = BACKUPS_DIR / f"data_{day_iso}.json"
        _atomic_write_text(bpath, raw_json)
        backups = sorted(BACKUPS_DIR.glob("data_*.json"), reverse=True)
        for old in backups[BACKUP_KEEP_FILES:]:
            old.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Failed to write daily data backup: %s", exc)


def save_site_data(data: dict) -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    for lp in LOGO_CANDIDATES:
        if lp.exists() and lp != DOCS_DIR / "logo.jpg":
            (DOCS_DIR / "logo.jpg").write_bytes(lp.read_bytes())
            break
    clv_list = [float(p["clv_pct"]) for p in data.get("picks", []) if p.get("clv_pct") is not None]
    data["clv_summary"] = {
        "tracked_count": len(clv_list),
        "avg_clv_pct": round(sum(clv_list) / len(clv_list), 2) if clv_list else None,
        "positive_clv_count": sum(1 for v in clv_list if v > 0),
    }
    data["updated_at"] = datetime.now(MSK).strftime("%d.%m.%Y %H:%M МСК")
    raw_json = json.dumps(data, ensure_ascii=False, indent=2)
    _atomic_write_text(SITE_DATA_FILE, raw_json)
    _atomic_write_text(DOCS_DIR / "data.js", f"window.PRO_SPORTIK_DATA = {raw_json};\n")
    _backup_site_data(raw_json)


def filter_idempotent_candidates(
    approved: list,
    existing_picks: list,
    today_iso: str,
    max_per_day: int = PICKS_PER_DAY,
) -> list:
    """
    Strict idempotency guard:
      - Never allow duplicate `event_id` already present in docs/data.json.
      - Never allow the same team pair within 24 hours.
      - Never exceed `max_per_day` (2) picks for `today_iso` even on repeated manual workflow_dispatch.
    `approved` items are tuples (pk, src, market, m_info).
    """
    existing_today_count = sum(1 for p in existing_picks if p.get("date") == today_iso)
    slots_left = max(0, max_per_day - existing_today_count)
    if slots_left <= 0:
        log.info("Idempotency guard: already %d/%d picks recorded for %s.", existing_today_count, max_per_day, today_iso)
        return []

    existing_eids = {p.get("event_id") for p in existing_picks if p.get("event_id")}

    def _parse_dt(iso_str: str):
        if not iso_str:
            return None
        try:
            return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            return None

    kept = []
    seen_new_eids = set()

    for item in approved:
        if len(kept) >= slots_left:
            break
        pk, src, market, m_info = item
        eid = src.get("event_id")
        if eid and (eid in existing_eids or eid in seen_new_eids):
            log.warning("Idempotency guard skipped duplicate event_id=%s (%s vs %s).", eid, src.get("home"), src.get("away"))
            continue

        cand_dt = _parse_dt(src.get("commence_time") or src.get("commence_utc") or "")
        dup_pair = False
        for ex in existing_picks:
            ex_home = ex.get("home_en") or ""
            ex_away = ex.get("away_en") or ""
            if not (ex_home and ex_away):
                continue
            same_pair = (
                (espn.same_team(ex_home, src.get("home", "")) and espn.same_team(ex_away, src.get("away", "")))
                or (espn.same_team(ex_home, src.get("away", "")) and espn.same_team(ex_away, src.get("home", "")))
            )
            if not same_pair:
                continue
            ex_dt = _parse_dt(ex.get("commence_time") or ex.get("commence_utc") or "")
            if cand_dt and ex_dt:
                if abs((cand_dt - ex_dt).total_seconds()) <= 24 * 3600:
                    dup_pair = True
                    break
            elif ex.get("date") == today_iso:
                dup_pair = True
                break

        if dup_pair:
            log.warning("Idempotency guard skipped duplicate team pair within 24h: %s vs %s.", src.get("home"), src.get("away"))
            continue

        if eid:
            seen_new_eids.add(eid)
        kept.append(item)

    return kept


def _format_picks_post(picks: list) -> str:
    lines = [
        "📊 <b>PRO-SPORTIK • ПРОГНОЗЫ ДНЯ</b>",
        f"<i>Виртуальный банк: флэт {FLAT_STAKE} € (2% от стартового банка {STARTING_BANK} €)</i>",
    ]
    for i, p in enumerate(picks, start=1):
        icon = "🏒" if p["sport"] == "Хоккей" else "⚽"
        open_odds = float(p.get("open_odds") or p.get("odds_open") or p.get("odds") or 1.75)
        scope_label = SCOPE_LABELS.get(p.get("time_scope", "regular_time"), p.get("time_scope", "Основное время"))
        sharp = p.get("sharp_odds")
        fair = p.get("fair_odds")
        ewma_e = p.get("ewma_edge_pct")
        if sharp and p.get("selection_path") == "B" and ewma_e is not None:
            math_line = (
                f"\n📐 Линия Pinnacle: <b>{float(sharp):.2f}</b> (справедливый кэф <b>{float(fair):.2f}</b>, "
                f"Pin <b>+{float(p.get('math_edge_pct', 0)):.1f}%</b> · EWMA <b>+{float(ewma_e):.1f}%</b>)"
            )
        elif sharp:
            math_line = f"\n📐 Линия Pinnacle: <b>{float(sharp):.2f}</b> (справедливый кэф <b>{float(fair):.2f}</b>, перевес <b>+{float(p.get('math_edge_pct', 0)):.1f}%</b>)"
        elif fair:
            math_line = f"\n📐 Модель EWMA + рынок: справедливый кэф <b>{float(fair):.2f}</b> (перевес <b>+{float(p.get('math_edge_pct', 0)):.1f}%</b>)"
        else:
            math_line = ""
        book_lbl = f" ({esc(p['bookmaker'])})" if p.get("bookmaker") else ""
        lines.append(
            f"<b>{i}. {icon} {esc(p['league'])} • {esc(p['kickoff'])}</b>\n"
            f"<b>{esc(p['match'])}</b>\n"
            f"🎯 Прогноз: <b>{esc(p['market'])}</b> ({esc(p.get('market_type', ''))}) — кэф <b>{open_odds:.2f}</b>{book_lbl}\n"
            f"⏱ Расчёт: <b>{esc(scope_label)}</b>{math_line}\n"
            f"💡 {esc(p['reasoning'])}"
        )
    return "\n\n".join(lines)


def mark_picks_published(pick_ids: set) -> None:
    site_data = load_site_data()
    changed = False
    for p in site_data.get("picks", []):
        if p.get("id") in pick_ids and not p.get("published"):
            p["published"] = True
            changed = True
    if changed:
        save_site_data(site_data)


def _mandatory_lessons_gate(ranked_candidates: list, by_id: dict, lessons: dict) -> list:
    guardrails = lessons.get("active_guardrails") or []
    det_passed = []
    seen_events = set()

    for pk in ranked_candidates:
        if pk.get("veto"):
            log.info("Gemini VETO on %s: %s", pk.get("event_id"), pk.get("veto_reason"))
            continue
        eid = pk.get("event_id")
        if not eid or eid in seen_events or eid not in by_id:
            continue
        src = by_id[eid]
        market = pk.get("market", "")
        if market not in src["math_markets"]:
            continue
        m_info = src["math_markets"][market]
        if not (ODDS_HARD_MIN <= float(m_info["book_odds"]) <= ODDS_CANDIDATE_MAX):
            continue
        ok_ban, reason = learning_engine.check_candidate_against_lessons(src, market, m_info["book_odds"], lessons)
        if not ok_ban:
            log.warning("Pre-pub gate rejected %s (%s): %s", src["home"], market, reason)
            continue
        policy = learning_engine.evaluate_segment_policy(src["league"], market, m_info["book_odds"], m_info["triggers"])
        if not policy["allowed"]:
            continue
        seen_events.add(eid)
        det_passed.append((pk, src, market, m_info))

    if len(det_passed) <= PICKS_PER_DAY or not guardrails:
        return det_passed[:PICKS_PER_DAY]

    audit_payload = [
        {
            "event_id": src["event_id"],
            "league": src["league"],
            "match": f"{src['home']} vs {src['away']}",
            "market": market,
            "odds": m_info["book_odds"],
            "fair_odds": m_info["fair_odds"],
            "reasoning": pk.get("reasoning_ru", ""),
        }
        for pk, src, market, m_info in det_passed
    ]
    audit_prompt = f"""Ты контролёр ошибок перед публикацией ставок PRO-SPORTIK.
Активные правила-запреты из lessons_hidden.json:
{json.dumps(guardrails, ensure_ascii=False)}

Кандидаты:
{json.dumps(audit_payload, ensure_ascii=False)}

Отметь event_id ТОЛЬКО тех кандидатов, которые напрямую повторяют зафиксированную системную ошибку из списка.
Верни JSON: {{"rejected_event_ids": ["..."]}}"""
    try:
        audit_res, _ = call_json(audit_prompt, tier="fast", temperature=0.1)
        rejected = set(audit_res.get("rejected_event_ids") or [])
        filtered = [item for item in det_passed if item[1]["event_id"] not in rejected]
        return filtered[:PICKS_PER_DAY]
    except GeminiError as exc:
        log.warning("Semantic lessons gate fallback: %s", exc)
    return det_passed[:PICKS_PER_DAY]


def select_daily_picks(force: bool = False, dry_run: bool = False) -> tuple:
    """
    Returns (selected_picks, post_html, factor_card_or_None, run_stats_dict).
    In dry_run=True mode, NEVER modifies docs/data.json, docs/data.js, or lessons_hidden.json!
    """
    site_data = load_site_data()
    today_iso = datetime.now(MSK).date().isoformat()
    existing_today = [p for p in site_data.get("picks", []) if p.get("date") == today_iso]

    if existing_today and not force and not dry_run:
        if all(p.get("published") for p in existing_today):
            log.info("Today's picks already generated and published (%d)", len(existing_today))
            return existing_today, "", None, {"cached": True}
        return existing_today, _format_picks_post(existing_today), None, {"cached": True}

    if force and existing_today and not dry_run:
        site_data["picks"] = [p for p in site_data["picks"] if p.get("date") != today_iso]

    snap = odds_snapshot.get_daily_snapshot(dry_run=dry_run)
    if snap.get("critical_api_failure"):
        run_stats = {
            "active_leagues_discovered": snap.get("active_leagues_discovered", 0),
            "discovered_league_names": snap.get("discovered_league_names", []),
            "leagues_scanned": snap.get("leagues", []),
            "events_scanned": 0,
            "shortlist_count": 0,
            "credits_spent": int(snap.get("credits_spent_stage1", 0)),
            "credits_remaining": snap.get("credits_remaining"),
            "critical_api_failure": True,
            "failure_reason": snap.get("failure_reason", "All Stage 1 Odds API requests failed"),
        }
        return [], "", None, run_stats

    lessons = learning_engine.load_lessons()

    shortlist, stage2_credits = math_model.build_value_shortlist(
        snap.get("events", []), lessons, max_items=SHORTLIST_SIZE, dry_run=dry_run, snap=snap
    )
    run_stats = {
        "active_leagues_discovered": snap.get("active_leagues_discovered", 0),
        "discovered_league_names": snap.get("discovered_league_names", []),
        "leagues_scanned": snap.get("leagues", []),
        "events_scanned": len(snap.get("events", [])),
        "shortlist_count": len(shortlist),
        "credits_spent": int(snap.get("credits_spent_stage1", 0)) + int(stage2_credits),
        "credits_remaining": snap.get("credits_remaining"),
        "dynamic_daily_cap": snap.get("dynamic_daily_cap"),
        "reserve_protected": bool(snap.get("reserve_protected")),
        "critical_api_failure": False,
    }

    if not shortlist:
        log.info("No matches passed Pinnacle/EWMA mathematical value filter today — skipping day (0 bets).")
        return [], "", None, run_stats

    verified_factors = factor_scan.scan(shortlist, dry_run=dry_run)
    factor_card = factor_scan.build_card(verified_factors, shortlist)

    owner_rules = OWNER_RULES_FILE.read_text(encoding="utf-8") if OWNER_RULES_FILE.exists() else ""
    work_rules = RULES_FILE.read_text(encoding="utf-8") if RULES_FILE.exists() else ""

    # Prepare compact shortlist payload for Gemini VETO auditor
    shortlist_view = [
        {
            "event_id": c["event_id"],
            "sport": c["sport"],
            "league": c["league"],
            "match": f"{c['home']} vs {c['away']}",
            "kickoff_msk": c["kickoff_msk"],
            "time_scope": c["time_scope"],
            "math_summary": c["math_summary"],
            "math_markets": c["math_markets"],
        }
        for c in shortlist
    ]

    prompt = f"""Ты жёсткий ревизор-аналитик канала PRO-SPORTIK с правом ВЕТО.
ВАЖНО:
1. Математический движок (эталон Pinnacle no-vig + исправленная модель Пуассона EWMA) УЖЕ отобрал в шорт-лист ТОЛЬКО рынки с доказанным перевесом в коридоре кэфов {ODDS_HARD_MIN}–{ODDS_CANDIDATE_MAX} по ВСЕМ рынкам (форы, ОЗ, ИТБ/ИТМ, тоталы, двойной шанс, исходы).
2. ПЕРЕД УТВЕРЖДЕНИЕМ каждой ставки ты ОБЯЗАН проверить через поиск (и переданные свежие факторы) актуальную ситуацию на день матча:
   - В ХОККЕЕ: кто стоит в воротах (основной вратарь или запасной бэкап), ключевые травмы, усталость бэк-ту-бэк.
   - В ФУТБОЛЕ: свежие травмы, дисквалификации, ротация перед кубками/еврокубками, мотивация, погода.
3. ПРАВО ВЕТО И ПРОПУСК ДНЯ: если по кандидату есть критические красные флаги — накладывай ВЕТО (veto: true) и отбрасывай ставку! Если сильных чистых вариантов нет — верни пустой список {{"picks": []}} (лучше 0 ставок, чем минус).
4. Отдавай приоритет разнообразию сильных рынков (Обе забьют, ИТБ/ИТМ, Форы, Двойной шанс, Тоталы) — НЕ зацикливайся на одном ТМ! Выбери от 0 до {PICKS_PER_DAY} лучших ставок (можно вернуть до 3–4 отранжированных без ВЕТО для резерва).

ЛИЧНЫЕ ПРАВИЛА ВЛАДЕЛЬЦА:
{owner_rules[:4500]}

АКТИВНЫЕ ПРАВИЛА ПАМЯТИ ОШИБОК (lessons_hidden.json):
{json.dumps(lessons.get("active_guardrails", []), ensure_ascii=False)}

ПОДТВЕРЖДЁННЫЕ ВНЕСТАТИСТИЧЕСКИЕ ФАКТОРЫ («Фактор вне таблицы»):
{json.dumps(verified_factors, ensure_ascii=False)}

МАТЕМАТИЧЕСКИЙ ШОРТ-ЛИСТ (доказанный перевес над Pinnacle / EWMA):
{json.dumps(shortlist_view, ensure_ascii=False)}

Верни СТРОГО JSON:
{{
  "picks": [
    {{
      "event_id": "...",
      "veto": false,
      "veto_reason": "",
      "league_ru": "Лига на русском",
      "match_ru": "Хозяева — Гости (на русском)",
      "market": "Точный ключ из math_markets (например: Ф1 (-1.5), Обе забьют — Да, ИТБ1 (1.5), ТБ (2.5), 1Х)",
      "key_factors": ["фактор 1", "фактор 2"],
      "reasoning_ru": "Спокойная, конкретная аргументация в 2–3 предложениях: почему здесь перевес по линии Pinnacle/модели и что подтверждает проверка составов/вратарей/мотивации."
    }}
  ]
}}"""
    res, deep_model = call_json(prompt, tier="deep", temperature=0.2, use_search=True)
    log.info("VETO auditor deep model: %s", deep_model)
    run_stats["deep_model"] = deep_model

    by_id = {c["event_id"]: c for c in shortlist}
    raw_ranked = list(res.get("picks") or [])
    approved = _mandatory_lessons_gate(raw_ranked, by_id, lessons)
    approved = filter_idempotent_candidates(approved, site_data.get("picks", []), today_iso, max_per_day=PICKS_PER_DAY)

    if not approved:
        log.info("VETO auditor / error gate / idempotency approved 0 picks today — skipping day cleanly.")
        return [], "", factor_card, run_stats

    added = []
    existing_today_offset = sum(1 for p in site_data.get("picks", []) if p.get("date") == today_iso)
    event_factor_ids = {f.get("event_id") for f in verified_factors}
    for idx, (pk, src, market, m_info) in enumerate(approved, start=existing_today_offset + 1):
        real_odds = round(float(m_info["book_odds"]), 2)
        triggers = list(m_info.get("triggers") or [])
        if src["event_id"] in event_factor_ids and "off_table_factor" not in triggers:
            triggers.append("off_table_factor")

        time_scope_code = src.get("time_scope", "regular_time")
        commence_iso = src.get("commence_time") or src["commence_utc"]
        record = {
            "id": f"{today_iso}-0{idx}",
            "event_id": src["event_id"],
            "sport_key": src["sport_key"],
            "espn_path": src.get("espn_path"),
            "commence_utc": commence_iso,
            "commence_time": commence_iso,
            "date": today_iso,
            "sport": src["sport"],
            "league": pk.get("league_ru") or src["league"],
            "match": pk.get("match_ru") or f"{src['home']} — {src['away']}",
            "home_en": src["home"],
            "away_en": src["away"],
            "kickoff": src["kickoff_msk"],
            "market": market,
            "market_key": m_info["market_key"],
            "market_type": m_info["market_type"],
            "selection_path": m_info.get("selection_path", "A"),
            "time_scope": time_scope_code,
            "odds_bucket": learning_engine.classify_odds_bucket(real_odds),
            "odds": real_odds,
            "open_odds": real_odds,
            "odds_open": real_odds,
            "bookmaker": m_info.get("bookmaker", "EU consensus"),
            "sharp_odds": m_info.get("sharp_odds"),
            "fair_odds": m_info["fair_odds"],
            "math_prob": m_info["effective_prob"],
            "math_edge_pct": m_info["edge_pct"],
            "ewma_edge_pct": m_info.get("ewma_edge_pct"),
            "expected_total": src["math_summary"]["expected_total"],
            "close_odds": None,
            "odds_close": None,
            "clv_pct": None,
            "reg_score": None,
            "final_score": None,
            "profit_units": 0.0,
            "triggers": triggers,
            "key_factors": pk.get("key_factors") or triggers,
            "stake": FLAT_STAKE,
            "status": "PENDING",
            "reasoning": pk.get("reasoning_ru", ""),
        }
        added.append(record)
        if not dry_run:
            site_data["picks"].append(record)

    post_html = _format_picks_post(added)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if dry_run:
        (OUT_DIR / "dry_run_predictions.html").write_text(post_html, encoding="utf-8")
        if factor_card:
            (OUT_DIR / "dry_run_factor_card.html").write_text(factor_card, encoding="utf-8")
    else:
        save_site_data(site_data)
        (OUT_DIR / "predictions_post.html").write_text(post_html, encoding="utf-8")
        if factor_card:
            (OUT_DIR / "factor_card.html").write_text(factor_card, encoding="utf-8")

    return added, post_html, factor_card, run_stats


def run_clv_update(force_now: bool = False, dry_run: bool = False) -> int:
    site_data = load_site_data()
    count = clv_tracker.capture_closing_lines(site_data, force_now=force_now, dry_run=dry_run)
    if count > 0 and not dry_run:
        save_site_data(site_data)
    return count


def settle_pending(dry_run: bool = False) -> tuple:
    """
    Uses unified settlement.py (ESPN + Gemini Search fallback for lower leagues):
      - Grades ALL markets respecting time_scope (regular_time vs incl_ot)
      - Records reg_score, final_score, status (WIN/LOSS/VOID/HALF_WIN/HALF_LOSS), profit_units
      - Runs CLV + boxscore xG post-mortem & learning_engine calibration
    """
    site_data = load_site_data()
    pending = [
        p for p in site_data.get("picks", [])
        if p.get("status") == "PENDING" and not p.get("needs_review")
    ]
    if not pending:
        log.info("Settle fast-exit: 0 active PENDING picks (0 API calls).")
        return [], None

    settled = []
    flagged_review = False
    for p in pending:
        score_info = settlement.fetch_score_with_fallback(p, dry_run=dry_run)
        if score_info.get("needs_review") and not p.get("needs_review"):
            p["needs_review"] = True
            flagged_review = True
            continue
        if not score_info.get("completed"):
            continue
        open_odds = float(p.get("open_odds") or p.get("odds_open") or p.get("odds") or 1.80)
        scope = p.get("time_scope") or ("incl_ot" if p.get("sport") == "Хоккей" else "regular_time")
        status, prof_units = settlement.grade_pick(
            market=p["market"],
            time_scope=scope,
            reg_score=score_info.get("reg_score"),
            final_score=score_info.get("final_score"),
            odds=open_odds,
            postponed_over_48h=bool(score_info.get("postponed_over_48h")),
        )
        if not status:
            continue
        p["status"] = status
        p["profit_units"] = prof_units
        p["reg_score"] = score_info.get("reg_score")
        p["final_score"] = score_info.get("final_score")
        p["score"] = score_info.get("final_score") or score_info.get("reg_score")
        p["_xg_summary"] = learning_engine.compute_boxscore_xg_summary(p["sport"], score_info.get("boxscore") or {})
        settled.append(p)

    if not settled:
        if flagged_review and not dry_run:
            save_site_data(site_data)
        return [], None
    if dry_run:
        for p in settled:
            p.pop("_xg_summary", None)
        return settled, None

    lessons = learning_engine.load_lessons()
    try:
        pm_prompt = f"""Проведи скрытую работу над ошибками ИИ-аналитика PRO-SPORTIK по завершённым ставкам.
Сравни исход со статистикой (_xg_summary) и CLV (clv_pct):
1. Если LOSS, но clv_pct > 0 и статистика подтверждает наш расчёт -> UNLUCKY_LOSS (дисперсия, НЕ создавай запрет!).
2. Если clv_pct < -1.0 или провал по игре -> ANALYTICAL_ERROR и короткое правило-запрет.
Матчи: {json.dumps(settled, ensure_ascii=False)}
Верни JSON: {{"reviews": [{{"pick_id":"...","match":"...","result":"...","verdict_type":"DESERVED_WIN|LUCKY_WIN|UNLUCKY_LOSS|ANALYTICAL_ERROR","root_cause":"...","silent_rule_adjustment":"...","structured_ban":{{"apply":false,"team":"","league":"","market_type":"","odds_bucket":""}}}}]}}"""
        pm_res, pm_model = call_json(pm_prompt, tier="deep")
        log.info("Post-mortem model: %s", pm_model)
        by_pid = {p["id"]: p for p in settled}
        exp_date = (datetime.now(MSK).date() + timedelta(days=14)).isoformat()

        for rv in pm_res.get("reviews", []):
            p_orig = by_pid.get(rv.get("pick_id"))
            if p_orig and p_orig["status"] == "LOSS" and (p_orig.get("clv_pct") or 0) > 0:
                # Preserve positive-CLV dispersion protection
                if rv.get("verdict_type") == "UNLUCKY_LOSS":
                    rv["silent_rule_adjustment"] = ""
                    rv["structured_ban"] = {"apply": False}

            lessons.setdefault("post_mortem_log", []).append({
                "pick_id": rv.get("pick_id"),
                "date": p_orig["date"] if p_orig else "",
                "match": rv.get("match"),
                "result": rv.get("result"),
                "clv_pct": p_orig.get("clv_pct") if p_orig else None,
                "verdict_type": rv.get("verdict_type"),
                "root_cause": rv.get("root_cause"),
                "silent_rule_adjustment": rv.get("silent_rule_adjustment", ""),
            })
            adj = (rv.get("silent_rule_adjustment") or "").strip()
            if adj and rv.get("verdict_type") in ("ANALYTICAL_ERROR", "LUCKY_WIN"):
                guardrails = lessons.setdefault("active_guardrails", [])
                if adj not in guardrails:
                    guardrails.append(adj)
                    lessons["active_guardrails"] = guardrails[-25:]
                sb = rv.get("structured_ban") or {}
                if sb.get("apply") and (sb.get("team") or (sb.get("league") and sb.get("market_type"))):
                    lessons.setdefault("structured_bans", []).append({
                        "team": (sb.get("team") or "").strip(),
                        "league": (sb.get("league") or "").strip(),
                        "market_type": (sb.get("market_type") or "").strip(),
                        "odds_bucket": (sb.get("odds_bucket") or "").strip(),
                        "reason": adj,
                        "expires_at": exp_date,
                    })
                    lessons["structured_bans"] = lessons["structured_bans"][-25:]
        lessons["post_mortem_log"] = lessons.get("post_mortem_log", [])[-150:]
        learning_engine.save_lessons(lessons)
    except (GeminiError, ValueError) as exc:
        log.warning("Silent post-mortem skipped: %s", exc)
    finally:
        for p in settled:
            if p.get("_xg_summary", {}).get("combined_est_xg") is not None:
                p["match_est_xg"] = p["_xg_summary"]["combined_est_xg"]
            p.pop("_xg_summary", None)

    weights = learning_engine.calibrate_from_history(site_data["picks"])
    site_data["learning_meta"] = {
        "updated_at": weights.get("updated_at", ""),
        "min_samples": weights.get("min_samples_rule", 15),
        "paused_segments": list((weights.get("paused_until") or {}).keys()),
    }
    save_site_data(site_data)
    return settled, None
