# -*- coding: utf-8 -*-
"""Telegram Bot API helpers (strictly text-only sendMessage, HTML parse mode, link previews disabled)."""
import html
import os

import requests

TEXT_LIMIT = 4096


def esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def _api(method: str) -> str:
    return f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"


def _fit_text_message(html_text: str, limit: int = TEXT_LIMIT) -> str:
    if len(html_text) <= limit:
        return html_text
    blocks = html_text.split("\n\n")
    while len(blocks) > 1 and len("\n\n".join(blocks)) > limit:
        blocks.pop()
    joined = "\n\n".join(blocks)
    return joined[:limit]


def send_message(text: str, button_text: str = "", button_url: str = "") -> None:
    """Sends a pure text HTML post via sendMessage with link previews strictly disabled (no images)."""
    payload = {
        "chat_id": os.environ["TELEGRAM_CHANNEL_ID"],
        "text": _fit_text_message(text, TEXT_LIMIT),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "link_preview_options": {"is_disabled": True},
    }
    if button_text and button_url.startswith("https://"):
        payload["reply_markup"] = {"inline_keyboard": [[{"text": button_text, "url": button_url}]]}
    resp = requests.post(_api("sendMessage"), json=payload, timeout=30)
    resp.raise_for_status()
