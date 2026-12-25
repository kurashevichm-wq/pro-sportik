#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PRO-SPORTIK — Главный оркестратор спортивной ИИ-аналитики (строго без общих новостей и без картинок).
Публикуются ТОЛЬКО: прогнозы дня, разборы результатов, «Сломанная линия» (при апсетах) и «Фактор вне таблицы».
Режимы запуска:
  --mode morning      (09:00 МСК: расчет ставок + обучение learning_engine + «Сломанная линия»)
  --mode predictions  (10:30 МСК: динамические лиги + Pinnacle/EWMA + «Фактор вне таблицы» + Gemini VETO + 0–2 прогноза)
  --mode clv          (предматчевая фиксация close_odds и CLV за 5–35 мин до старта)
  --mode settle       (00:30 МСК: ночной расчет матчей и калибровка весов)
  --mode all          (полный цикл)
Флаги:
  --publish           (отправка текстовых постов в Telegram-канал @pro_sportik_ai)
  --dry-run           (сухой прогон: без отправки в Telegram и без изменения docs/data.json / банка)
"""
import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import broken_line
import predictions
import telegram_client
from config import OUT_DIR, load_env

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
log = logging.getLogger("pro_sportik")


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="PRO-SPORTIK AI Orchestrator")
    parser.add_argument("--mode", default="all", choices=["morning", "predictions", "clv", "settle", "all"])
    parser.add_argument("--publish", action="store_true", help="Publish generated text posts to Telegram channel")
    parser.add_argument("--force", action="store_true", help="Regenerate today's picks / force immediate CLV check")
    parser.add_argument("--dry-run", action="store_true", help="Dry run: no Telegram sending, no bank/data.json writes")
    args = parser.parse_args()

    do_publish = args.publish and not args.dry_run
    site_url = os.environ.get("SITE_URL", "").strip()

    if args.mode == "clv":
        updated = predictions.run_clv_update(force_now=args.force, dry_run=args.dry_run)
        log.info("CLV pre-kickoff check finished: %d picks updated.", updated)
        return

    if args.mode in ("morning", "settle", "all"):
        settled, _ = predictions.settle_pending(dry_run=args.dry_run)
        log.info("Settled pending picks: %d", len(settled))

    if args.mode in ("morning", "all"):
        # General morning news digest is permanently disabled; run only «Сломанная линия»
        upset_post, upsets = broken_line.analyze_recent_upsets()
        if upset_post:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            (OUT_DIR / "broken_line_post.html").write_text(upset_post, encoding="utf-8")
            log.info("Broken-line rubric triggered: %d upsets", len(upsets))
            if do_publish:
                telegram_client.send_message(upset_post)
        else:
            log.info("Broken-line rubric silent (no hard favourite upsets).")

    if args.mode in ("predictions", "all"):
        picks, post_html, factor_card, stats = predictions.select_daily_picks(force=args.force, dry_run=args.dry_run)
        log.info("Run stats: %s", stats)
        if stats.get("critical_api_failure"):
            log.error("CRITICAL API FAILURE: %s", stats.get("failure_reason", "Odds API unavailable"))
            sys.exit(1)
        if factor_card:
            log.info("Off-table factor card triggered!")
            if do_publish:
                telegram_client.send_message(factor_card)
        else:
            log.info("Off-table factor card silent (no HIGH verified factor today).")

        if picks and post_html:
            log.info("Daily picks ready: %d picks", len(picks))
            if do_publish:
                telegram_client.send_message(
                    post_html,
                    button_text="📊 Открыть полную статистику",
                    button_url=site_url,
                )
                predictions.mark_picks_published({p["id"] for p in picks})
        else:
            log.info("0 picks approved today (strict VETO / value discipline).")


if __name__ == "__main__":
    main()
