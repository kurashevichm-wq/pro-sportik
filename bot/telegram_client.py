# -*- coding: utf-8 -*-
"""Telegram Bot API helpers (HTML parse mode)."""
import html
import json
import os

import requests

CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096


def esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def _api(method: str) -> str:
    return f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"


def send_message(text: str, button_text: str = "", button_url: str = "") -> None:
    payload = {
        "chat_id": os.environ["TELEGRAM_CHANNEL_ID"],
        "text": text[:TEXT_LIMIT],
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }
    if button_text and button_url.startswith("https://"):
        payload["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": button_text, "url": button_url}]]})
    resp = requests.post(_api("sendMessage"), data=payload, timeout=30)
    resp.raise_for_status()


def send_photo(photo_path, caption: str) -> None:
    """Sends a photo; if the caption is longer than Telegram allows, sends text as a follow-up message."""
    short = caption if len(caption) <= CAPTION_LIMIT else ""
    with open(photo_path, "rb") as fh:
        resp = requests.post(
            _api("sendPhoto"),
            data={"chat_id": os.environ["TELEGRAM_CHANNEL_ID"], "caption": short, "parse_mode": "HTML"},
            files={"photo": fh},
            timeout=60,
        )
    resp.raise_for_status()
    if not short:
        send_message(caption)
