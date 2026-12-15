#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PRO-SPORTIK — Главный оркестратор автоматической спортивной ИИ-системы.
Режимы запуска:
  --mode morning      (09:00 МСК: расчет вчерашних ставок + скрытая память ошибок + утренняя газета + рубрика «Сломанная линия»)
  --mode predictions  (10:30 МСК: эконом-снимок линии БК + «Фактор вне таблицы» + 2 прогноза дня + обновление мини-сайта)
  --mode settle       (00:30 МСК: ночной расчет завершившихся матчей и обновление банка / lessons_hidden.json)
  --mode all          (полный прогон всех модулей)
Добавьте --publish для реальной отправки постов в Telegram-канал @pro_sportik_ai.
"""
import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import broken_line
import newspaper
import predictions
import telegram_client
from config import load_env

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
log = logging.getLogger("pro_sportik")


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="PRO-SPORTIK AI Orchestrator")
    parser.add_argument("--mode", default="all", choices=["morning", "predictions", "settle", "all"])
    parser.add_argument("--publish", action="store_true", help="Publish generated posts to Telegram channel")
    parser.add_argument("--force", action="store_true", help="Regenerate today's picks even if already present")
    args = parser.parse_args()

    site_url = os.environ.get("SITE_URL", "").strip()

    if args.mode in ("morning", "settle", "all"):
        settled, _ = predictions.settle_pending()
        log.info("Settled pending picks: %d", len(settled))

    if args.mode in ("morning", "all"):
        cover_path, caption, stories = newspaper.generate()
        log.info("Morning newspaper ready: %d stories -> %s", len(stories), cover_path)
        if args.publish:
            telegram_client.send_photo(cover_path, caption)

        upset_post, upsets = broken_line.analyze_recent_upsets()
        if upset_post:
            (cover_path.parent.parent / "output" / "broken_line_post.html").write_text(upset_post, encoding="utf-8")
            log.info("Broken-line rubric triggered: %d upsets", len(upsets))
            if args.publish:
                telegram_client.send_message(upset_post)
        else:
            log.info("Broken-line rubric silent (no hard favourite upsets).")

    if args.mode in ("predictions", "all"):
        picks, post_html, factor_card = predictions.select_daily_picks(force=args.force)
        if factor_card:
            log.info("Off-table factor card triggered!")
            if args.publish:
                telegram_client.send_message(factor_card)
        else:
            log.info("Off-table factor card silent (no HIGH verified factor today).")

        if picks and post_html:
            log.info("Daily picks ready: %d picks", len(picks))
            if args.publish:
                telegram_client.send_message(
                    post_html,
                    button_text="📊 Открыть полную статистику",
                    button_url=site_url,
                )
                predictions.mark_picks_published({p["id"] for p in picks})


if __name__ == "__main__":
    main()
