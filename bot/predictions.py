# -*- coding: utf-8 -*-
"""Daily 2 predictions (fast shortlist -> off-table factor scan -> deep Thinking pick selection) + settlement."""
import json
import logging
import re
from datetime import datetime, timedelta

import espn
import factor_scan
import odds_snapshot
from config import (
    DOCS_DIR, FLAT_STAKE, LEAGUES, LESSONS_FILE, LOGO_CANDIDATES, MIN_EXPECTED_VALUE, MSK, ODDS_CANDIDATE_MAX,
    ODDS_HARD_MIN, ODDS_WORKING_MIN, OUT_DIR, OWNER_RULES_FILE, PICKS_PER_DAY, ROOT, RULES_FILE, SHORTLIST_SIZE,
    SITE_DATA_FILE, STARTING_BANK,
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
    data["updated_at"] = datetime.now(MSK).strftime("%d.%m.%Y %H:%M МСК")
    raw_json = json.dumps(data, ensure_ascii=False, indent=2)
    SITE_DATA_FILE.write_text(raw_json, encoding="utf-8")
    (DOCS_DIR / "data.js").write_text(f"window.PRO_SPORTIK_DATA = {raw_json};\n", encoding="utf-8")


def _enrich_candidates(events: list) -> list:
    espn_cache = {}
    candidates = []
    for ev in events:
        viable_totals = {
            k: v for k, v in (ev.get("totals") or {}).items()
            if ODDS_HARD_MIN <= float(v) <= ODDS_CANDIDATE_MAX
        }
        if not viable_totals:
            continue
        start_utc = datetime.fromisoformat(ev["commence_utc"])
        ck = (ev["espn_path"], start_utc.strftime("%Y%m%d"))
        if ck not in espn_cache:
            espn_cache[ck] = espn.events_around(ev["espn_path"], start_utc, 0, 0)
        m = espn.find_event(espn_cache[ck], ev["home"], ev["away"], start_utc) or {}
        candidates.append({
            **ev,
            "viable_totals": viable_totals,
            "home_record": m.get("home_record", ""),
            "away_record": m.get("away_record", ""),
            "home_form": m.get("home_form", ""),
            "away_form": m.get("away_form", ""),
            "venue_city": m.get("venue_city", ""),
        })
    return candidates


def _shortlist_fast(candidates: list) -> list:
    if len(candidates) <= SHORTLIST_SIZE:
        return candidates
    brief = [
        {
            "event_id": c["event_id"], "sport": c["sport"], "league": c["league"],
            "match": f"{c['home']} vs {c['away']}", "kickoff": c["kickoff_msk"],
            "home_record": c["home_record"], "away_record": c["away_record"],
            "home_form": c["home_form"], "away_form": c["away_form"],
            "totals": c["viable_totals"], "h2h": c.get("h2h", {}),
        }
        for c in candidates
    ]
    prompt = f"""Ты проводишь первичный отсев матчей для ИИ-аналитика PRO-SPORTIK.
Отбери до {SHORTLIST_SIZE} самых перспективных и статистически прозрачных матчей (включи и футбол, и хоккей, если оба есть в списке), где есть рабочие тоталы с коэффициентами от {ODDS_WORKING_MIN} до 2.25.
Отсеивай мутные/товарищеские игры и матчи с экстремальным перекосом без ценности.
Верни JSON: {{"event_ids": ["..."]}}
Кандидаты:
{json.dumps(brief, ensure_ascii=False)}"""
    try:
        res, model = call_json(prompt, tier="fast")
        log.info("Fast shortlist model: %s", model)
        chosen_ids = set(res.get("event_ids", []))
        picked = [c for c in candidates if c["event_id"] in chosen_ids]
        if len(picked) >= 2:
            return picked[:SHORTLIST_SIZE]
    except GeminiError as exc:
        log.warning("Shortlist fallback to top candidates: %s", exc)
    return candidates[:SHORTLIST_SIZE]


def _format_picks_post(picks: list) -> str:
    lines = [
        "📊 <b>PRO-SPORTIK • ПРОГНОЗЫ ДНЯ</b>",
        f"<i>Виртуальный банк: флэт {FLAT_STAKE} € (2% от стартового банка {STARTING_BANK} €)</i>",
    ]
    for i, p in enumerate(picks, start=1):
        icon = "🏒" if p["sport"] == "Хоккей" else "⚽"
        lines.append(
            f"<b>{i}. {icon} {esc(p['league'])} • {esc(p['kickoff'])}</b>\n"
            f"<b>{esc(p['match'])}</b>\n"
            f"🎯 Прогноз: <b>{esc(p['market'])}</b> — кэф <b>{float(p['odds']):.2f}</b>\n"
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


def select_daily_picks(force: bool = False) -> tuple:
    """
    Runs:
    1) Economical daily odds snapshot (cached)
    2) Fast Flash shortlist
    3) Off-table factor scan (Google News RSS local languages + Open-Meteo kickoff weather)
    4) Deep Thinking model final selection of strictly 2 picks
    Returns (added_picks, predictions_post_html, factor_card_html_or_None).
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
    candidates = _enrich_candidates(snap.get("events", []))
    if not candidates:
        log.warning("No candidate matches with viable totals found today.")
        return [], "", None

    shortlist = _shortlist_fast(candidates)
    verified_factors = factor_scan.scan(shortlist)
    factor_card = factor_scan.build_card(verified_factors, shortlist)

    owner_rules = OWNER_RULES_FILE.read_text(encoding="utf-8") if OWNER_RULES_FILE.exists() else ""
    work_rules = RULES_FILE.read_text(encoding="utf-8") if RULES_FILE.exists() else ""
    lessons = json.loads(LESSONS_FILE.read_text(encoding="utf-8")) if LESSONS_FILE.exists() else {}

    prompt = f"""Ты главный спортивный ИИ-аналитик проекта PRO-SPORTIK.
ГЛАВНЫЕ ЛИЧНЫЕ ПРАВИЛА ВЛАДЕЛЬЦА (абсолютный приоритет):
{owner_rules}

РАБОЧАЯ БАЗА ПРАВИЛ И КНИГ:
{work_rules[:6500]}

СКРЫТАЯ ПАМЯТЬ РАБОТЫ НАД ОШИБКАМИ (учти молча, не упоминай ее в тексте поста):
{json.dumps(lessons.get("active_guardrails", []), ensure_ascii=False)}

ПОДТВЕРЖДЕННЫЕ ВНЕСТАТИСТИЧЕСКИЕ ФАКТОРЫ («Фактор вне таблицы» — используй как скрытый фильтр):
{json.dumps(verified_factors, ensure_ascii=False)}

ШОРТ-ЛИСТ СЕГОДНЯШНИХ РЕАЛЬНЫХ МАТЧЕЙ И ЕВРОПЕЙСКИХ КОЭФФИЦИЕНТОВ:
{json.dumps(shortlist, ensure_ascii=False)}

ЗАДАЧА:
1. Проведи глубокий сценарный анализ (быстрый гол, равный счет к концовке, удаления, плотность календаря, погода/вратари) и оцени собственную вероятность исхода P_our до привязки к линии.
2. Выбери СТРОГО {PICKS_PER_DAY} самых надежных прогноза дня с математическим перевесом (P_our * odds >= {MIN_EXPECTED_VALUE}).
3. РЫНКИ: выбирай тоталы СТРОГО из поля viable_totals конкретного матча (не выдумывай рынки и коэффициенты, которых нет в viable_totals!). Чистые победы и форы НЕ брать.
4. КОЭФФИЦИЕНТЫ: рабочий минимум {ODDS_WORKING_MIN} (снижение до {ODDS_HARD_MIN} допустимо только в крайнем случае исключительной надежности).

Верни JSON:
{{
  "picks": [
    {{
      "event_id": "...",
      "sport": "Футбол или Хоккей",
      "league": "Название лиги на русском",
      "match_ru": "Хозяева — Гости (на русском)",
      "market": "Точный ключ из viable_totals, например ТБ (2.5) или ТМ (5.5)",
      "odds": 1.82,
      "p_our": 0.59,
      "reasoning_ru": "Спокойная, плотная аналитическая аргументация в 2-3 предложениях (конкретные факты, стиль, ключевой сценарий игры и почему здесь валуй) без капса, без воды и без слов ЖБ/верняк."
    }}
  ]
}}"""
    res, deep_model = call_json(prompt, tier="deep", temperature=0.25)
    log.info("Final picks deep Thinking model: %s", deep_model)

    by_id = {c["event_id"]: c for c in shortlist}
    added = []
    for idx, pk in enumerate(res.get("picks", [])[:PICKS_PER_DAY], start=1):
        src = by_id.get(pk.get("event_id")) or shortlist[min(idx - 1, len(shortlist) - 1)]
        market = pk.get("market", "")
        if market not in src["viable_totals"]:
            # Snap to closest real priced market >= 1.70 (or >= 1.60) so odds are 100% real
            preferred = [kv for kv in src["viable_totals"].items() if kv[1] >= ODDS_WORKING_MIN]
            fallback = list(src["viable_totals"].items())
            market, real_odds = (preferred or fallback)[0]
        else:
            real_odds = float(src["viable_totals"][market])

        record = {
            "id": f"{today_iso}-0{idx}",
            "event_id": src["event_id"],
            "espn_path": src["espn_path"],
            "commence_utc": src["commence_utc"],
            "date": today_iso,
            "sport": src["sport"],
            "league": pk.get("league") or src["league"],
            "match": pk.get("match_ru") or f"{src['home']} — {src['away']}",
            "home_en": src["home"],
            "away_en": src["away"],
            "kickoff": src["kickoff_msk"],
            "market": market,
            "odds": round(real_odds, 2),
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


def _grade_total(market: str, total_goals: int):
    m = re.search(r"(ТБ|ТМ)\s*\(?([0-9]+(?:\.[0-9]+)?)\)?", market)
    if not m:
        return None
    side, line = m.group(1), float(m.group(2))
    # Quarter Asian lines (.25 / .75) or standard .0 / .5 lines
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


def settle_pending() -> tuple:
    """Checks finished scores for PENDING picks, updates bank/data.json and silently updates lessons_hidden.json."""
    site_data = load_site_data()
    pending = [p for p in site_data.get("picks", []) if p.get("status") == "PENDING"]
    if not pending:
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
        p["boxscore"] = espn.summary_stats(espn_path, ev["espn_id"])
        settled.append(p)

    if not settled:
        return [], None

    # Silent error post-mortem using Deep Thinking model (never shown in subscriber reports)
    if LESSONS_FILE.exists():
        try:
            lessons = json.loads(LESSONS_FILE.read_text(encoding="utf-8"))
            pm_prompt = f"""Проведи скрытую внутреннюю работу над ошибками ИИ-аналитика PRO-SPORTIK по завершенным прогнозам.
Разбирай КАЖДЫЙ матч — и выигрыши, и проигрыши (отделяй закономерный расчет от случайного везения/дисперсии):
{json.dumps(settled, ensure_ascii=False)}

Верни JSON:
{{
  "reviews": [
    {{
      "pick_id": "...",
      "match": "...",
      "result": "WIN|LOSS|VOID",
      "verdict_type": "DESERVED_WIN|LUCKY_WIN|UNLUCKY_LOSS|ANALYTICAL_ERROR",
      "root_cause": "Честная причина по статистике матча",
      "silent_rule_adjustment": "Короткое правило-предохранитель на будущее (заполняй только для ANALYTICAL_ERROR или LUCKY_WIN, иначе пустая строка)"
    }}
  ]
}}"""
            pm_res, pm_model = call_json(pm_prompt, tier="deep")
            log.info("Silent post-mortem model: %s", pm_model)
            for rv in pm_res.get("reviews", []):
                lessons.setdefault("post_mortem_log", []).append(rv)
                adj = (rv.get("silent_rule_adjustment") or "").strip()
                if adj and rv.get("verdict_type") in ("ANALYTICAL_ERROR", "LUCKY_WIN"):
                    if adj not in lessons.setdefault("active_guardrails", []):
                        lessons["active_guardrails"].append(adj)
                        lessons["active_guardrails"] = lessons["active_guardrails"][-20:]
            lessons["post_mortem_log"] = lessons.get("post_mortem_log", [])[-120:]
            for p in settled:
                p.pop("boxscore", None)
            LESSONS_FILE.write_text(json.dumps(lessons, ensure_ascii=False, indent=2), encoding="utf-8")
        except (GeminiError, ValueError) as exc:
            log.warning("Silent post-mortem skipped: %s", exc)
            for p in settled:
                p.pop("boxscore", None)

    save_site_data(site_data)
    return settled, None
