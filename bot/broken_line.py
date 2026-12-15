# -*- coding: utf-8 -*-
"""Rubric «Сломанная линия» (section 9): post-mortem of hard favourite upsets from saved pre-match odds."""
import json
import logging
from datetime import datetime

import espn
import odds_snapshot
from config import (
    BROKEN_LINE_LOG, BROKEN_LINE_MAX_POSTS, BROKEN_LINE_VERDICTS, DATA_DIR, FOOTBALL_FAV_DROP_POINTS_MAX,
    FOOTBALL_FAV_LOSS_MAX, HOCKEY_DOG_MIN, HOCKEY_FAV_MAX, LESSONS_FILE, MSK,
)
from gemini_client import GeminiError, call_json
from telegram_client import esc

log = logging.getLogger("broken_line")


def _load_reported() -> set:
    if BROKEN_LINE_LOG.exists():
        try:
            return set(json.loads(BROKEN_LINE_LOG.read_text(encoding="utf-8")))
        except ValueError:
            return set()
    return set()


def _save_reported(ids: set) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BROKEN_LINE_LOG.write_text(json.dumps(sorted(ids)[-400:], ensure_ascii=False, indent=1), encoding="utf-8")


def _detect_upset(ev: dict, match: dict):
    """Checks strict pre-match thresholds from section 9 of moi_pravila.md.md."""
    h2h = ev.get("h2h") or {}
    h_odds, a_odds = h2h.get("home"), h2h.get("away")
    hs, as_ = match.get("home_score"), match.get("away_score")
    if not h_odds or not a_odds or hs is None or as_ is None:
        return None

    if h_odds <= a_odds:
        fav_team, dog_team, fav_odds, dog_odds, fav_goals, dog_goals = (
            ev["home"], ev["away"], h_odds, a_odds, hs, as_
        )
    else:
        fav_team, dog_team, fav_odds, dog_odds, fav_goals, dog_goals = (
            ev["away"], ev["home"], a_odds, h_odds, as_, hs
        )

    if ev["sport"] == "Футбол":
        if fav_odds <= FOOTBALL_FAV_LOSS_MAX and fav_goals < dog_goals:
            trigger = f"фаворит за {fav_odds:.2f} проиграл"
        elif fav_odds <= FOOTBALL_FAV_DROP_POINTS_MAX and fav_goals <= dog_goals:
            trigger = f"суперфаворит за {fav_odds:.2f} потерял очки"
        else:
            return None
    elif ev["sport"] == "Хоккей":
        if fav_odds <= HOCKEY_FAV_MAX and dog_odds >= HOCKEY_DOG_MIN and fav_goals < dog_goals:
            trigger = f"фаворит за {fav_odds:.2f} уступил андердогу за {dog_odds:.2f}"
        else:
            return None
    else:
        return None

    stats = espn.summary_stats(ev["espn_path"], match["espn_id"])
    return {
        "event_id": ev["event_id"],
        "sport": ev["sport"],
        "league": ev["league"],
        "home": ev["home"],
        "away": ev["away"],
        "score": f"{hs}:{as_}",
        "status_detail": match.get("status_detail", ""),
        "fav_team": fav_team,
        "dog_team": dog_team,
        "fav_odds": fav_odds,
        "dog_odds": dog_odds,
        "trigger": trigger,
        "boxscore_stats": stats,
    }


def _record_streak_in_lessons(analyses: list) -> None:
    """Section 9 rule: if a team gets 'Провал по делу' twice in a row, store a guardrail in lessons_hidden.json."""
    if not LESSONS_FILE.exists():
        return
    try:
        lessons = json.loads(LESSONS_FILE.read_text(encoding="utf-8"))
    except ValueError:
        return

    streaks = lessons.setdefault("deserved_fail_streaks", {})
    guardrails = lessons.setdefault("active_guardrails", [])
    changed = False

    for item in analyses:
        team = item.get("fav_team", "")
        verdict = item.get("verdict", "")
        if not team:
            continue
        if verdict == "Провал по делу":
            streaks[team] = int(streaks.get(team, 0)) + 1
            changed = True
            if streaks[team] >= 2:
                note = (
                    f"СЛОМАННАЯ ЛИНИЯ: клуб {team} получил вердикт «Провал по делу» {streaks[team]} раза подряд — "
                    f"не переоценивать статус фаворита и атакующий ИТБ этой команды до стабилизации игры."
                )
                if note not in guardrails:
                    guardrails.append(note)
                    lessons["active_guardrails"] = guardrails[-20:]
        else:
            if streaks.get(team, 0) != 0:
                streaks[team] = 0
                changed = True

    if changed:
        LESSONS_FILE.write_text(json.dumps(lessons, ensure_ascii=False, indent=2), encoding="utf-8")


def analyze_recent_upsets():
    """
    Scans saved odds snapshots (0 extra Odds API credits), finds finished hard upsets,
    and returns (telegram_post_html_or_None, raw_analyses_list).
    """
    reported = _load_reported()
    snapshots = odds_snapshot.recent_snapshots(days=3)
    if not snapshots:
        return None, []

    espn_cache = {}
    upsets = []
    seen_now = set()

    for snap in snapshots:
        for ev in snap.get("events", []):
            eid = ev.get("event_id")
            if not eid or eid in reported or eid in seen_now or not ev.get("h2h"):
                continue
            start_utc = datetime.fromisoformat(ev["commence_utc"])
            cache_key = (ev["espn_path"], start_utc.strftime("%Y%m%d"))
            if cache_key not in espn_cache:
                espn_cache[cache_key] = espn.events_around(ev["espn_path"], start_utc, days_back=0, days_fwd=0)
            match = espn.find_event(espn_cache[cache_key], ev["home"], ev["away"], start_utc)
            if not match or not match.get("completed"):
                continue
            seen_now.add(eid)
            upset = _detect_upset(ev, match)
            if upset:
                upsets.append(upset)
            else:
                reported.add(eid)

    if not upsets:
        _save_reported(reported)
        return None, []

    upsets.sort(key=lambda u: u["fav_odds"])
    top_upsets = upsets[:BROKEN_LINE_MAX_POSTS]

    prompt = f"""Ты аналитик рубрики «Сломанная линия» канала PRO-SPORTIK.
Перед тобой реальные громкие апсеты прошедшего игрового дня, прошедшие жесткий порог предматчевой линии, вместе со статистикой матча:
{json.dumps(top_upsets, ensure_ascii=False)}

Для каждого матча:
1. Дай краткий, сухой разбор по цифрам (удары, попадания в створ, сейвы вратаря, владение, удаления/красные карточки, реализация большинства — используй реальные цифры из boxscore_stats).
2. Вынеси СТРОГО один из трех вердиктов:
   - "Чистая дисперсия" (фаворит доминировал по моментам и ударам, но вратарь соперника поймал кураж / не везло в завершении)
   - "Сломал фактор" (раннее удаление, травма, пенальти или конкретный форс-мажор перевернул игру)
   - "Провал по делу" (фаворит выглядел безыдейно, уступил или не создал перевеса по качеству игры)
3. Добавь 1 короткую фразу-вывод с прицелом на следующий тур.

Верни JSON:
{{
  "items": [
    {{
      "event_id": "...",
      "match_ru": "Команда 1 — Команда 2",
      "league_ru": "Лига",
      "fav_team": "Имя фаворита как во входных данных",
      "numbers_breakdown": "1-2 плотных предложения с цифрами матча",
      "verdict": "Чистая дисперсия | Сломал фактор | Провал по делу",
      "next_round_note": "Короткий вывод на следующий тур"
    }}
  ]
}}"""
    try:
        res, model = call_json(prompt, tier="deep")
        log.info("Broken-line analysis model: %s", model)
        ai_items = {it["event_id"]: it for it in res.get("items", []) if it.get("event_id")}
    except GeminiError as exc:
        log.warning("Broken-line AI failed: %s", exc)
        return None, []

    blocks = ["⚡ <b>СЛОМАННАЯ ЛИНИЯ • РАЗБОР ГРОМКИХ АПСЕТОВ</b>"]
    final_records = []
    for u in top_upsets:
        ai = ai_items.get(u["event_id"], {})
        verdict = ai.get("verdict", "Провал по делу")
        if not any(v in verdict for v in BROKEN_LINE_VERDICTS):
            verdict = "Провал по делу"
        for canonical in BROKEN_LINE_VERDICTS:
            if canonical in verdict:
                verdict = canonical
                break
        icon = "🏒" if u["sport"] == "Хоккей" else "⚽"
        match_title = ai.get("match_ru") or f"{u['home']} — {u['away']}"
        ot_tag = " (ОТ/Б)" if ("OT" in u["status_detail"] or "SO" in u["status_detail"]) else ""
        blocks.append(
            f"{icon} <b>{esc(match_title)} — {esc(u['score'])}{ot_tag}</b>\n"
            f"<i>{esc(u['league'])} • Предматчевая линия: {esc(u['trigger'])}</i>\n"
            f"📊 {esc(ai.get('numbers_breakdown', ''))}\n"
            f"⚖️ <b>Вердикт:</b> {esc(verdict)}. {esc(ai.get('next_round_note', ''))}"
        )
        final_records.append({**u, "verdict": verdict, "analysis": ai})
        reported.add(u["event_id"])

    _save_reported(reported)
    _record_streak_in_lessons(final_records)
    return "\n\n".join(blocks), final_records
