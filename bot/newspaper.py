# -*- coding: utf-8 -*-
"""Morning newspaper module (section 7): top-5 overnight football & hockey stories (strictly text-only, no images)."""
import json
import logging
from datetime import datetime

import espn
from config import LEAGUES, MSK, OUT_DIR
from gemini_client import call_json
from telegram_client import esc

log = logging.getLogger("newspaper")


def generate() -> tuple:
    """Collects overnight football & hockey stories and builds a clean formatted text-only Telegram HTML post."""
    football_raw, hockey_raw = [], []
    seen = set()

    for sport, league, espn_path, _, _ in LEAGUES:
        lim = 10 if sport == "Хоккей" else 4
        bucket = hockey_raw if sport == "Хоккей" else football_raw
        for art in espn.fetch_news(espn_path, limit=lim):
            hl = art["headline"]
            if hl in seen or ";" in hl or "espn fc" in hl.lower():
                continue
            seen.add(hl)
            bucket.append({"sport": sport, "league": league, **art})

    raw = []
    for item in (football_raw[:22] + hockey_raw[:10]):
        raw.append({"idx": len(raw), **item})

    prompt = f"""Ты главный редактор утренней спортивной сводки Telegram-канала PRO-SPORTIK.
Публикации выходят СТРОГО в текстовом формате, без картинок.
Соблюдай правила:
1. Тематика СТРОГО только футбол и хоккей. В подборке из 5 новостей обязательно должны быть и футбол, и хоккей!
2. Отбери ровно 5 самых громких и цепляющих событий за вечер и ночь: сенсации, поражения топ-клубов, скандалы, инсайды, громкие травмы/трансферы/отставки, яркий околоспорт.
3. СТРОЖАЙШИЙ ЗАПРЕТ НА ВЫДУМКИ: используй ТОЛЬКО факты, имена и детали, прямо указанные в полях headline и description выбранного элемента! Ничего не додумывай от себя.
4. ОФОРМЛЕНИЕ: каждая новость — яркий емкий заголовок (headline_ru) и четкая суть события в 1–2 предложениях без воды (summary_ru). Не режь текст искусственно под старые лимиты подписей к фото.

Верни JSON:
{{
  "stories": [
    {{
      "idx": 0,
      "sport": "Футбол или Хоккей",
      "tag": "ГЛАВНАЯ ТЕМА | ФУТБОЛ | ХОККЕЙ | СКАНДАЛ | ИНСАЙД",
      "headline_ru": "Хлесткий газетный заголовок на русском",
      "summary_ru": "Суть события строго по фактам источника в 1–2 предложениях"
    }}
  ]
}}
Свежие новости:
{json.dumps(raw[:34], ensure_ascii=False)}"""
    res, model = call_json(prompt, tier="fast", temperature=0.2)
    log.info("Newspaper text editor model: %s", model)

    stories = list(res.get("stories", []))[:5]
    date_str = datetime.now(MSK).strftime("%d.%m.%Y")
    nums = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
    lines = [
        f"🗞 <b>PRO-SPORTIK • УТРЕННЯЯ ГАЗЕТА ({date_str})</b>\n"
        f"<i>Футбол • Хоккей — топ-5 событий за вечер и ночь</i>"
    ]
    for i, st in enumerate(stories):
        icon = "🏒" if st.get("sport") == "Хоккей" else "⚽"
        tag = (st.get("tag") or st.get("sport") or "").upper().strip()
        tag_prefix = f"[{esc(tag)}] " if tag else ""
        lines.append(
            f"{nums[i]} {icon} <b>{tag_prefix}{esc(st.get('headline_ru', ''))}</b>\n"
            f"{esc(st.get('summary_ru', ''))}"
        )

    post_html = "\n\n".join(lines)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "newspaper_post.html").write_text(post_html, encoding="utf-8")
    return post_html, stories
