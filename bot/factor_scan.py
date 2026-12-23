# -*- coding: utf-8 -*-
"""Module «Фактор вне таблицы» (section 8): verified off-table facts from local-language news + weather."""
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus, urlparse

import requests

import espn
from config import (
    FACTOR_KEYWORDS, FACTORS_DIR, HTTP_UA, LEAGUE_META, MSK, OFFICIAL_DOMAINS, WEATHER_FROST_C, WEATHER_GUST_KMH,
    WEATHER_PRECIP_MM_H,
)
from gemini_client import GeminiError, call_json
from telegram_client import esc

log = logging.getLogger("factor")
RSS_URL = "https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={ceid}"
MAX_ITEMS_PER_TEAM = 8
MAX_AGE_HOURS = 72


def _locale_for(ev: dict):
    meta = LEAGUE_META.get(ev.get("sport_key", ""))
    if meta:
        return meta[2]
    return ("en-GB", "GB", "GB:en", "en")


def _domain(url: str) -> str:
    host = urlparse(url or "").netloc.lower()
    return host[4:] if host.startswith("www.") else host


def _fetch_rss(team: str, locale) -> list:
    hl, gl, ceid, lang = locale
    query = f'"{team}" {FACTOR_KEYWORDS.get(lang, FACTOR_KEYWORDS["en"])} when:3d'
    url = RSS_URL.format(q=quote_plus(query), hl=hl, gl=gl, ceid=ceid)
    try:
        resp = requests.get(url, headers={"User-Agent": HTTP_UA}, timeout=15)
        if resp.status_code != 200:
            return []
        root = ET.fromstring(resp.content)
    except (requests.RequestException, ET.ParseError):
        return []
    now = datetime.now(timezone.utc)
    items = []
    for node in root.iter("item"):
        source = node.find("source")
        try:
            published = parsedate_to_datetime(node.findtext("pubDate", ""))
        except (TypeError, ValueError):
            continue
        if (now - published).total_seconds() > MAX_AGE_HOURS * 3600:
            continue
        items.append({
            "title": (node.findtext("title") or "").strip(),
            "link": (node.findtext("link") or "").strip(),
            "publisher": (source.text or "").strip() if source is not None else "",
            "publisher_domain": _domain(source.get("url", "")) if source is not None else "",
            "published": published.astimezone(MSK).strftime("%d.%m %H:%M"),
        })
        if len(items) >= MAX_ITEMS_PER_TEAM:
            break
    return items


def _weather_fact(event: dict):
    """Football only: Open-Meteo forecast at kickoff for the venue city (primary data source)."""
    if event["sport"] != "Футбол" or not event.get("espn_path"):
        return None
    start = datetime.fromisoformat(event["commence_utc"])
    espn_events = espn.events_around(event["espn_path"], start, 0, 0)
    match = espn.find_event(espn_events, event["home"], event["away"], start)
    city = (match or {}).get("venue_city", "")
    if not city:
        return None
    try:
        geo = requests.get("https://geocoding-api.open-meteo.com/v1/search",
                           params={"name": city, "count": 1}, timeout=15).json()
        place = (geo.get("results") or [None])[0]
        if not place:
            return None
        fc = requests.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": place["latitude"], "longitude": place["longitude"],
            "hourly": "temperature_2m,precipitation,wind_gusts_10m", "timezone": "UTC", "forecast_days": 3,
        }, timeout=15).json()
    except (requests.RequestException, ValueError, KeyError):
        return None
    hours = fc.get("hourly", {})
    target = start.strftime("%Y-%m-%dT%H:00")
    if target not in hours.get("time", []):
        return None
    i = hours["time"].index(target)
    gust, rain, temp = hours["wind_gusts_10m"][i], hours["precipitation"][i], hours["temperature_2m"][i]
    problems = []
    if gust is not None and gust >= WEATHER_GUST_KMH:
        problems.append(f"порывы ветра до {gust:.0f} км/ч")
    if rain is not None and rain >= WEATHER_PRECIP_MM_H:
        problems.append(f"осадки {rain:.1f} мм/ч (риск тяжелого поля)")
    if temp is not None and temp <= WEATHER_FROST_C:
        problems.append(f"мороз {temp:.0f}°C")
    if not problems:
        return None
    return {
        "event_id": event["event_id"],
        "category": "Экстремальная погода",
        "fact_ru": f"Прогноз на время матча ({city}): " + ", ".join(problems) + ".",
        "impact_ru": "Мешает комбинационной игре и точным передачам, смещает вероятность к низовому сценарию.",
        "affected_market": "Тоталы (риск для ТБ)",
        "strength": "HIGH",
        "sources": [{"publisher": "Open-Meteo (метеоданные)", "link": "https://open-meteo.com"}],
        "verified": True,
    }


def scan(shortlist: list, dry_run: bool = False) -> list:
    """Returns verified facts for shortlisted events. Unverified rumours are dropped in code, not only by AI."""
    news_items = []
    for ev in shortlist:
        locale = _locale_for(ev)
        for team in (ev["home"], ev["away"]):
            for item in _fetch_rss(team, locale):
                item["id"] = len(news_items)
                item["event_id"] = ev["event_id"]
                item["team"] = team
                news_items.append(item)

    facts = []
    if news_items:
        events_brief = [{"event_id": e["event_id"], "match": f"{e['home']} vs {e['away']}", "league": e["league"],
                         "kickoff": e["kickoff_msk"]} for e in shortlist]
        prompt = f"""Ты проверяешь закулисные факторы перед матчами (только футбол и хоккей).
Матчи: {json.dumps(events_brief, ensure_ascii=False)}
Свежие заголовки локальных СМИ (id, событие, команда, издание, заголовок):
{json.dumps([{k: n[k] for k in ('id', 'event_id', 'team', 'publisher', 'title', 'published')} for n in news_items], ensure_ascii=False)}

Найди ТОЛЬКО реальные внестатистические факторы, относящиеся к конкретному матчу из списка:
ротация/прямые слова тренера, решенные турнирные задачи, задержки зарплат/бойкот/разлад, отставка тренера накануне,
вспышка болезни в команде, тяжелая логистика (отмена рейсов, ночные переезды, перенос матча).
Слухи, трансферные сплетни, мнения болельщиков, старые травмы и общие превью — игнорируй.
Для каждого факта перечисли id ВСЕХ заголовков, которые подтверждают ИМЕННО этот факт.
Верни JSON: {{"facts": [{{"event_id": "...", "category": "...", "fact_ru": "Сухо, 1 предложение", "impact_ru": "На что влияет в игре, 1 предложение", "affected_market": "Какой рынок затронут", "strength": "HIGH|MEDIUM|LOW", "item_ids": [0, 3]}}]}}
Если ничего стоящего нет — верни {{"facts": []}}."""
        try:
            result, model = call_json(prompt, tier="fast")
            log.info("Factor clustering model: %s", model)
            facts = result.get("facts", [])
        except GeminiError as exc:
            log.warning("Factor scan AI failed: %s", exc)
            facts = []

    verified = []
    valid_events = {e["event_id"] for e in shortlist}
    by_id = {n["id"]: n for n in news_items}
    for fact in facts:
        items = [by_id[i] for i in fact.get("item_ids", []) if isinstance(i, int) and i in by_id]
        if fact.get("event_id") not in valid_events or not items:
            continue
        domains = {n["publisher_domain"] or n["publisher"].lower() for n in items}
        official = any(d.endswith(od) for d in domains for od in OFFICIAL_DOMAINS)
        team_site = any(re.sub(r"[^a-z]", "", n["team"].lower())[:6] in d.replace(".", "") for n in items for d in domains)
        if len(domains) >= 2 or official or team_site:
            fact["sources"] = [{"publisher": n["publisher"], "link": n["link"]} for n in items[:3]]
            fact["verified"] = True
            verified.append(fact)

    for ev in shortlist:
        weather = _weather_fact(ev)
        if weather:
            verified.append(weather)

    if not dry_run:
        FACTORS_DIR.mkdir(parents=True, exist_ok=True)
        day = datetime.now(MSK).date().isoformat()
        (FACTORS_DIR / f"{day}.json").write_text(json.dumps(verified, ensure_ascii=False, indent=1), encoding="utf-8")
    return verified


def build_card(facts: list, shortlist: list):
    """Card text for strong verified facts only; None means 'post nothing' (silence rule)."""
    strong = [f for f in facts if f.get("verified") and f.get("strength") == "HIGH"][:2]
    if not strong:
        return None
    events = {e["event_id"]: e for e in shortlist}
    parts = ["🔎 <b>ФАКТОР ВНЕ ТАБЛИЦЫ</b>"]
    for fact in strong:
        ev = events[fact["event_id"]]
        icon = "🏒" if ev["sport"] == "Хоккей" else "⚽"
        sources = ", ".join(f'<a href="{esc(s["link"])}">{esc(s["publisher"])}</a>' for s in fact["sources"])
        parts.append(
            f"{icon} <b>{esc(ev['home'])} — {esc(ev['away'])}</b> | {esc(ev['league'])}, {esc(ev['kickoff_msk'])}\n"
            f"📌 <b>Факт:</b> {esc(fact['fact_ru'])}\n"
            f"🎯 <b>Влияет на:</b> {esc(fact['impact_ru'])} ({esc(fact.get('affected_market', ''))})\n"
            f"🔗 <b>Источник:</b> {sources}"
        )
    return "\n\n".join(parts)
