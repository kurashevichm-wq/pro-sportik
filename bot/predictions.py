# -*- coding: utf-8 -*-
"""
Daily 2 predictions & self-learning settlement pipeline:
  1) Python Mathematical Poisson + Form + xG/Save% engine computes fair_odds and filters ONLY +EV markets.
  2) Off-table factor scan (Google News RSS local languages + Open-Meteo kickoff weather).
  3) Gemini (Thinking) analyses context, motivation, TOP.MD/news & off-table factors to rank top picks.
  4) Mandatory pre-publication gate checks candidates against active error rules in lessons_hidden.json.
  5) Post-match settlement combines score + real boxscore xG/shots/saves/cards + CLV and runs learning_engine.
"""
import json
import logging
import re
from datetime import datetime, timedelta

import clv_tracker
import espn
import factor_scan
import learning_engine
import math_model
import odds_snapshot
from config import (
    DOCS_DIR, FLAT_STAKE, LEAGUES, LESSONS_FILE, LOGO_CANDIDATES, MSK, ODDS_HARD_MIN, ODDS_WORKING_MIN,
    OUT_DIR, OWNER_RULES_FILE, PICKS_PER_DAY, ROOT, RULES_FILE, SHORTLIST_SIZE, SITE_DATA_FILE, STARTING_BANK,
)
from gemini_client import GeminiError, call_json
from telegram_client import esc

log = logging.getLogger("predictions")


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


def save_site_data(data: dict) -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    for lp in LOGO_CANDIDATES:
        if lp.exists() and lp != DOCS_DIR / "logo.jpg":
            (DOCS_DIR / "logo.jpg").write_bytes(lp.read_bytes())
            break
    # Recompute top-level CLV summary for fast dashboard access
    clv_list = [float(p["clv_pct"]) for p in data.get("picks", []) if p.get("clv_pct") is not None]
    data["clv_summary"] = {
        "tracked_count": len(clv_list),
        "avg_clv_pct": round(sum(clv_list) / len(clv_list), 2) if clv_list else None,
        "positive_clv_count": sum(1 for v in clv_list if v > 0),
    }
    data["updated_at"] = datetime.now(MSK).strftime("%d.%m.%Y %H:%M МСК")
    raw_json = json.dumps(data, ensure_ascii=False, indent=2)
    SITE_DATA_FILE.write_text(raw_json, encoding="utf-8")
    (DOCS_DIR / "data.js").write_text(f"window.PRO_SPORTIK_DATA = {raw_json};\n", encoding="utf-8")


def _format_picks_post(picks: list) -> str:
    lines = [
        "📊 <b>PRO-SPORTIK • ПРОГНОЗЫ ДНЯ</b>",
        f"<i>Виртуальный банк: флэт {FLAT_STAKE} € (2% от стартового банка {STARTING_BANK} €)</i>",
    ]
    for i, p in enumerate(picks, start=1):
        icon = "🏒" if p["sport"] == "Хоккей" else "⚽"
        open_odds = float(p.get("odds_open") or p.get("odds") or 1.75)
        fair = p.get("fair_odds")
        math_line = (
            f"\n📐 Матем. модель: справедливый кэф <b>{float(fair):.2f}</b> (перевес <b>+{float(p.get('math_edge_pct', 0)):.1f}%</b>)"
            if fair else ""
        )
        lines.append(
            f"<b>{i}. {icon} {esc(p['league'])} • {esc(p['kickoff'])}</b>\n"
            f"<b>{esc(p['match'])}</b>\n"
            f"🎯 Прогноз: <b>{esc(p['market'])}</b> — кэф <b>{open_odds:.2f}</b>{math_line}\n"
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
    """
    Mandatory pre-publication gate (Requirement #3):
    1) Deterministically filters against structured_bans & PAUSED segments.
    2) Audits candidates against active_guardrails text rules in lessons_hidden.json via fast AI gate.
    """
    guardrails = lessons.get("active_guardrails") or []
    det_passed = []
    seen_events = set()

    for pk in ranked_candidates:
        eid = pk.get("event_id")
        if not eid or eid in seen_events or eid not in by_id:
            continue
        src = by_id[eid]
        market = pk.get("market", "")
        if market not in src["math_markets"]:
            # Pick best mathematically priced market for this event
            best_m = max(src["math_markets"].values(), key=lambda m: m["weighted_score"])
            market = best_m["market"]
        m_info = src["math_markets"][market]
        ok_ban, reason = learning_engine.check_candidate_against_lessons(src, market, m_info["book_odds"], lessons)
        if not ok_ban:
            log.warning("Pre-pub gate rejected %s (%s): %s", src["home"], market, reason)
            continue
        policy = learning_engine.evaluate_segment_policy(src["league"], market, m_info["book_odds"], m_info["triggers"])
        if not policy["allowed"]:
            log.warning("Pre-pub gate rejected paused segment %s (%s): %s", src["league"], market, policy["paused_reasons"])
            continue
        seen_events.add(eid)
        det_passed.append((pk, src, market, m_info))

    if len(det_passed) <= PICKS_PER_DAY or not guardrails:
        return det_passed[:PICKS_PER_DAY]

    # Secondary semantic audit against textual error rules in lessons_hidden.json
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
    audit_prompt = f"""Ты строгий контролер ошибок перед публикацией прогнозов PRO-SPORTIK.
Активные правила-запреты из памяти прошлых системных ошибок (lessons_hidden.json):
{json.dumps(guardrails, ensure_ascii=False)}

Кандидаты на публикацию (уже прошли математический фильтр Пуассона book_odds > fair_odds):
{json.dumps(audit_payload, ensure_ascii=False)}

Отметь event_id кандидатов, которые ПОВТОРЯЮТ конкретную зафиксированную системную ошибку из списка выше (не бракуй кандидатов без реального нарушения конкретного правила!).
Верни JSON: {{"rejected_event_ids": ["..."]}}"""
    try:
        audit_res, _ = call_json(audit_prompt, tier="fast", temperature=0.1)
        rejected = set(audit_res.get("rejected_event_ids") or [])
        filtered = [item for item in det_passed if item[1]["event_id"] not in rejected]
        if len(filtered) >= PICKS_PER_DAY:
            return filtered[:PICKS_PER_DAY]
    except GeminiError as exc:
        log.warning("Semantic lessons gate fallback to deterministic check: %s", exc)

    return det_passed[:PICKS_PER_DAY]


def select_daily_picks(force: bool = False) -> tuple:
    """
    Full mathematical + contextual selection pipeline:
      1) Daily Odds API snapshot (cached)
      2) Python Poisson + Form + xG/Save% model computes fair_odds & filters ONLY book_odds > fair_odds
      3) Off-table factor scan (Google News RSS local languages + Open-Meteo kickoff weather)
      4) Gemini (Thinking) evaluates tactical context & ranks top choices
      5) Mandatory pre-publication lessons_hidden.json gate approves final 2 picks
    """
    site_data = load_site_data()
    today_iso = datetime.now(MSK).date().isoformat()
    existing_today = [p for p in site_data.get("picks", []) if p.get("date") == today_iso]
    if existing_today and not force:
        if all(p.get("published") for p in existing_today):
            log.info("Today's picks already generated and published (%d)", len(existing_today))
            return existing_today, "", None
        log.info("Today's picks exist from dry-run but were not published yet — preparing Telegram post.")
        f_card = None
        f_path = ROOT / "data" / "factors" / f"{today_iso}.json"
        if f_path.exists():
            try:
                saved_facts = json.loads(f_path.read_text(encoding="utf-8"))
                snap_ev = (odds_snapshot.load_snapshot(today_iso) or {}).get("events", [])
                if isinstance(saved_facts, list) and not any(f.get("card_published") for f in saved_facts):
                    f_card = factor_scan.build_card(saved_facts, snap_ev)
                    for f in saved_facts:
                        f["card_published"] = True
                    f_path.write_text(json.dumps(saved_facts, ensure_ascii=False, indent=1), encoding="utf-8")
            except (ValueError, KeyError):
                f_card = None
        return existing_today, _format_picks_post(existing_today), f_card

    if force and existing_today:
        site_data["picks"] = [p for p in site_data["picks"] if p.get("date") != today_iso]

    snap = odds_snapshot.get_daily_snapshot()
    lessons = learning_engine.load_lessons()

    # Step 1: Strictly mathematical pre-filtering (Poisson + Form + xG/Save% + calibrated weights)
    shortlist = math_model.build_value_shortlist(snap.get("events", []), lessons, max_items=SHORTLIST_SIZE)
    if not shortlist:
        log.warning("No matches passed mathematical +EV filter over Poisson fair odds today.")
        return [], "", None

    # Step 2: Off-table factor scan on the mathematical +EV shortlist
    verified_factors = factor_scan.scan(shortlist)
    factor_card = factor_scan.build_card(verified_factors, shortlist)

    owner_rules = OWNER_RULES_FILE.read_text(encoding="utf-8") if OWNER_RULES_FILE.exists() else ""
    work_rules = RULES_FILE.read_text(encoding="utf-8") if RULES_FILE.exists() else ""

    # Step 3: Gemini Deep Thinking analyses tactical context & ranks top 4 from proven +EV shortlist
    prompt = f"""Ты главный спортивный ИИ-аналитик проекта PRO-SPORTIK.
ВАЖНО — РАЗДЕЛЕНИЕ РОЛЕЙ:
Математический движок Python (Пуассон + поправки на форму без выбросов + сплиты Дома/В гостях + xG/сейвы вратарей) УЖЕ рассчитал вероятности, справедливые коэффициенты (fair_odds) и отобрал ТОЛЬКО рынки с реальным математическим перевесом (book_odds > fair_odds) в поле math_markets.
НЕ угадывай вероятности «на глаз» — опирайся на готовые цифры math_summary и math_markets!

ГЛАВНЫЕ ЛИЧНЫЕ ПРАВИЛА ВЛАДЕЛЬЦА:
{owner_rules}

РАБОЧАЯ БАЗА ПРАВИЛ:
{work_rules[:5500]}

АКТИВНЫЕ ПРАВИЛА ИЗ ПАМЯТИ ОШИБОК (не повторять эти ошибки!):
{json.dumps(lessons.get("active_guardrails", []), ensure_ascii=False)}

ПОДТВЕРЖДЕННЫЕ ФАКТОРЫ («Фактор вне таблицы» — учти в контексте и триггерах):
{json.dumps(verified_factors, ensure_ascii=False)}

ШОРТ-ЛИСТ МАТЧЕЙ С ДОКАЗАННЫМ МАТЕМАТИЧЕСКИМ ПЕРЕВЕСОМ (book_odds > fair_odds):
{json.dumps(shortlist, ensure_ascii=False)}

ЗАДАЧА:
1. Проверь контекст, турнирную мотивацию, тактическую совместимость, плотность графика и «Фактор вне таблицы».
2. Отранжируй до 4 лучших прогнозов (в порядке убывания надежности; первые {PICKS_PER_DAY} пойдут в публикацию после финального фильтра ошибок).
3. Выбирай рынок СТРОГО из ключей math_markets конкретного матча (коэффициент предпочтительно >= {ODDS_WORKING_MIN}, минимум {ODDS_HARD_MIN}).

Верни JSON:
{{
  "picks": [
    {{
      "event_id": "...",
      "league_ru": "Название лиги на русском",
      "match_ru": "Хозяева — Гости (на русском)",
      "market": "Точный ключ из math_markets, например ТМ (6.5) или ТБ (2.5)",
      "key_factors": ["краткий фактор 1", "краткий фактор 2"],
      "reasoning_ru": "Спокойная аргументация в 2-3 предложениях: свяжи цифры модели (темп/xG/вратари) с тактическим сценарием матча и контекстом (без капса и штампов)."
    }}
  ]
}}"""
    res, deep_model = call_json(prompt, tier="deep", temperature=0.2)
    log.info("Contextual selection deep Thinking model: %s", deep_model)

    by_id = {c["event_id"]: c for c in shortlist}
    raw_ranked = list(res.get("picks") or [])
    # Append remaining math-ranked shortlist items as clean backups in case pre-pub gate rejects a pick
    chosen_eids = {p.get("event_id") for p in raw_ranked}
    for c in shortlist:
        if c["event_id"] not in chosen_eids:
            best_m = max(c["math_markets"].values(), key=lambda m: m["weighted_score"])
            raw_ranked.append({
                "event_id": c["event_id"],
                "league_ru": c["league"],
                "match_ru": f"{c['home']} — {c['away']}",
                "market": best_m["market"],
                "key_factors": best_m["triggers"],
                "reasoning_ru": f"Математическая модель оценивает ожидаемый тотал матча в {c['math_summary']['expected_total']} (справедливый кэф {best_m['fair_odds']:.2f} против {best_m['book_odds']:.2f} в линии БК).",
            })

    # Step 4: Mandatory pre-publication gate against lessons_hidden.json
    approved = _mandatory_lessons_gate(raw_ranked, by_id, lessons)

    added = []
    event_factor_ids = {f.get("event_id") for f in verified_factors}
    for idx, (pk, src, market, m_info) in enumerate(approved, start=1):
        real_odds = round(float(m_info["book_odds"]), 2)
        triggers = list(m_info.get("triggers") or ["poisson_value"])
        if src["event_id"] in event_factor_ids and "off_table_factor" not in triggers:
            triggers.append("off_table_factor")

        record = {
            "id": f"{today_iso}-0{idx}",
            "event_id": src["event_id"],
            "sport_key": src["sport_key"],
            "espn_path": src["espn_path"],
            "commence_utc": src["commence_utc"],
            "date": today_iso,
            "sport": src["sport"],
            "league": pk.get("league_ru") or src["league"],
            "match": pk.get("match_ru") or f"{src['home']} — {src['away']}",
            "home_en": src["home"],
            "away_en": src["away"],
            "kickoff": src["kickoff_msk"],
            "market": market,
            "market_type": learning_engine.classify_market_type(market),
            "odds_bucket": learning_engine.classify_odds_bucket(real_odds),
            "odds": real_odds,
            "odds_open": real_odds,
            "fair_odds": m_info["fair_odds"],
            "math_prob": m_info["effective_prob"],
            "math_edge_pct": m_info["edge_pct"],
            "expected_total": src["math_summary"]["expected_total"],
            "odds_close": None,
            "clv_pct": None,
            "triggers": triggers,
            "key_factors": pk.get("key_factors") or triggers,
            "stake": FLAT_STAKE,
            "status": "PENDING",
            "reasoning": pk.get("reasoning_ru", ""),
        }
        site_data["picks"].append(record)
        added.append(record)

    save_site_data(site_data)

    post_html = _format_picks_post(added)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "predictions_post.html").write_text(post_html, encoding="utf-8")
    if factor_card:
        (OUT_DIR / "factor_card.html").write_text(factor_card, encoding="utf-8")
    return added, post_html, factor_card


def run_clv_update(force_now: bool = False) -> int:
    """Lightweight pre-kickoff closing odds check (saves to data.json/data.js only if at least 1 pick updated)."""
    site_data = load_site_data()
    count = clv_tracker.capture_closing_lines(site_data, force_now=force_now)
    if count > 0:
        save_site_data(site_data)
    return count


def _grade_total(market: str, total_goals: int):
    m = re.search(r"(ТБ|ТМ)\s*\(?([0-9]+(?:\.[0-9]+)?)\)?", market)
    if not m:
        return None
    side, line = m.group(1), float(m.group(2))
    frac = round(line - int(line), 2)
    if frac in (0.25, 0.75):
        lines = [line - 0.25, line + 0.25]
        outcomes = [_grade_total(f"{side} ({ln})", total_goals) for ln in lines]
        if "WIN" in outcomes and "VOID" in outcomes:
            return "WIN"
        if "LOSS" in outcomes and "VOID" in outcomes:
            return "LOSS"
    if abs(total_goals - line) < 1e-9:
        return "VOID"
    if (side == "ТБ" and total_goals > line) or (side == "ТМ" and total_goals < line):
        return "WIN"
    return "LOSS"


def _stats_supported_pick(market: str, xg_summary: dict) -> bool:
    """Checks whether actual match shot-based xG supported our Over/Under side."""
    m = re.search(r"(ТБ|ТМ)\s*\(?([0-9]+(?:\.[0-9]+)?)\)?", market or "")
    est = xg_summary.get("combined_est_xg")
    if not m or est is None:
        return False
    side, line = m.group(1), float(m.group(2))
    if side == "ТБ":
        return float(est) >= line - 0.15
    return float(est) <= line + 0.15


def settle_pending() -> tuple:
    """
    1) Grades finished PENDING picks from ESPN scoreboards + real boxscore stats.
    2) Compares outcome with real game stats (shots, xG, red cards, saves) AND CLV (odds_open vs odds_close):
       - Positive CLV + game xG in our favor on a loss -> marked as UNLUCKY_LOSS (dispersion, do NOT break strategy).
       - Negative CLV or collapse by game stats -> records short rule + structured ban in lessons_hidden.json.
    3) Runs learning_engine.calibrate_from_history() across all settled picks (>=15 sample guard).
    """
    site_data = load_site_data()
    pending = [p for p in site_data.get("picks", []) if p.get("status") == "PENDING"]
    if not pending:
        # Still keep calibration file fresh if settled picks exist
        if any(p.get("status") in ("WIN", "LOSS", "VOID") for p in site_data.get("picks", [])):
            learning_engine.calibrate_from_history(site_data["picks"])
        return [], None

    path_map = {lg[1]: lg[2] for lg in LEAGUES}
    settled = []
    for p in pending:
        espn_path = p.get("espn_path") or path_map.get(p.get("league", ""), "")
        if not espn_path:
            continue
        center = (
            datetime.fromisoformat(p["commence_utc"])
            if p.get("commence_utc")
            else datetime.fromisoformat(p["date"] + "T12:00:00+00:00")
        )
        events = espn.events_around(espn_path, center, days_back=1, days_fwd=1)
        home_en = p.get("home_en") or p["match"].split("—")[0].strip()
        away_en = p.get("away_en") or p["match"].split("—")[-1].strip()
        ev = espn.find_event(events, home_en, away_en, center, max_hours=30.0)
        if not ev or not ev.get("completed") or ev["home_score"] is None or ev["away_score"] is None:
            continue
        total_score = ev["home_score"] + ev["away_score"]
        verdict = _grade_total(p["market"], total_score)
        if not verdict:
            continue
        p["status"] = verdict
        p["score"] = f"{ev['home_score']}:{ev['away_score']}"
        raw_box = espn.summary_stats(espn_path, ev["espn_id"])
        p["_boxscore"] = raw_box
        p["_xg_summary"] = learning_engine.compute_boxscore_xg_summary(p["sport"], raw_box)
        settled.append(p)

    if not settled:
        return [], None

    lessons = learning_engine.load_lessons()
    try:
        pm_prompt = f"""Проведи глубокую скрытую работу над ошибками ИИ-аналитика PRO-SPORTIK по завершенным прогнозам.
КРИТИЧЕСКОЕ ПРАВИЛО ОЦЕНКИ (СЧЕТ + СТАТИСТИКА МАТЧА _xg_summary + CLV clv_pct):
1. Если прогноз проиграл (LOSS), НО линия закрытия ушла в нашу пользу (clv_pct > 0) И по реальной статистике матча (_xg_summary: удары, combined_est_xg, сейвы) наш расчет был верным — ОБЯЗАТЕЛЬНО ставь verdict_type = "UNLUCKY_LOSS" (чистая дисперсия), НЕ создавай правило-запрет (silent_rule_adjustment = "" и ban = null), чтобы не ломать рабочую стратегию!
2. Если линия закрытия ушла против нас (clv_pct < -1.0) ИЛИ команда/тотал провалились по самой игре (_xg_summary противоречит нашему прогнозу) — ставь "ANALYTICAL_ERROR" (или "LUCKY_WIN", если ставка случайно доехала вопреки плохим цифрам) и сформируй конкретное короткое правило-запрет.

Данные рассчитанных матчей:
{json.dumps(settled, ensure_ascii=False)}

Верни JSON:
{{
  "reviews": [
    {{
      "pick_id": "...",
      "match": "...",
      "result": "WIN|LOSS|VOID",
      "verdict_type": "DESERVED_WIN|LUCKY_WIN|UNLUCKY_LOSS|ANALYTICAL_ERROR",
      "root_cause": "Разбор по счету, xG/броскам/сейвам/удалениям и CLV",
      "silent_rule_adjustment": "Короткое правило-запрет (ТОЛЬКО для ANALYTICAL_ERROR или LUCKY_WIN, иначе пустая строка)",
      "structured_ban": {{
        "apply": false,
        "team": "Точное английское имя клуба из home_en/away_en если ошибка связана с конкретной командой, иначе пусто",
        "league": "Название лиги если запрет на связку лига+рынок, иначе пусто",
        "market_type": "ТБ или ТМ или пусто",
        "odds_bucket": "1.60-1.79 | 1.80-1.99 | 2.00+ | пусто"
      }}
    }}
  ]
}}"""
        pm_res, pm_model = call_json(pm_prompt, tier="deep")
        log.info("CLV+xG post-mortem model: %s", pm_model)
        by_pid = {p["id"]: p for p in settled}
        exp_date = (datetime.now(MSK).date() + timedelta(days=14)).isoformat()

        for rv in pm_res.get("reviews", []):
            p_orig = by_pid.get(rv.get("pick_id"))
            # Hard code safeguard: never penalize a positive-CLV + positive-xG loss!
            if p_orig and p_orig["status"] == "LOSS":
                clv_val = p_orig.get("clv_pct")
                if (clv_val is not None and clv_val > 0) and _stats_supported_pick(p_orig["market"], p_orig.get("_xg_summary", {})):
                    rv["verdict_type"] = "UNLUCKY_LOSS"
                    rv["silent_rule_adjustment"] = ""
                    rv["structured_ban"] = {"apply": False}

            lessons.setdefault("post_mortem_log", []).append({
                "pick_id": rv.get("pick_id"),
                "date": p_orig["date"] if p_orig else "",
                "match": rv.get("match"),
                "result": rv.get("result"),
                "clv_pct": p_orig.get("clv_pct") if p_orig else None,
                "match_est_xg": (p_orig.get("_xg_summary") or {}).get("combined_est_xg") if p_orig else None,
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
            p.pop("_boxscore", None)
            p.pop("_xg_summary", None)

    weights = learning_engine.calibrate_from_history(site_data["picks"])
    site_data["learning_meta"] = {
        "updated_at": weights.get("updated_at", ""),
        "min_samples": weights.get("min_samples_rule", 15),
        "paused_segments": list((weights.get("paused_until") or {}).keys()),
    }
    save_site_data(site_data)
    return settled, None
