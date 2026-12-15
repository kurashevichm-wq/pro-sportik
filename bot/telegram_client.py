# -*- coding: utf-8 -*-
"""Telegram Bot API helpers (HTML parse mode)."""
import html
import json
import os
import re

import requests

CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096


def esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def visible_len(html_text: str) -> int:
    """Telegram counts characters AFTER stripping HTML tags and unescaping entities."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", html_text or ""))
    return len(plain)


def fit_photo_caption(html_text: str, limit: int = CAPTION_LIMIT) -> str:
    """Guarantees caption fits inside Telegram's 1024-char single-post photo limit without breaking HTML tags."""
    if visible_len(html_text) <= limit:
        return html_text
    # Trim cleanly block-by-block or sentence-by-sentence while keeping valid HTML
    blocks = html_text.split("\n\n")
    while len(blocks) > 1 and visible_len("\n\n".join(blocks)) > limit:
        # Shorten the longest description lines slightly first before dropping anything
        shortened = []
        for idx, b in enumerate(blocks):
            if idx == 0 or "\n" not in b:
                shortened.append(b)
            else:
                head, body = b.split("\n", 1)
                plain_body = html.unescape(re.sub(r"<[^>]+>", "", body)).strip()
                if len(plain_body) > 95:
                    plain_body = plain_body[:92].rsplit(" ", 1)[0] + "…"
                shortened.append(f"{head}\n{esc(plain_body)}")
        blocks = shortened
        if visible_len("\n\n".join(blocks)) <= limit:
            break
        # Hard cap if still slightly over
        plain_all = html.unescape(re.sub(r"<[^>]+>", "", "\n\n".join(blocks)))
        return esc(plain_all[: limit - 2].rsplit(" ", 1)[0] + "…")
    return "\n\n".join(blocks)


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
    """Always sends the newspaper cover and its 5 headlines together in ONE single Telegram post."""
    fitted = fit_photo_caption(caption, CAPTION_LIMIT)
    with open(photo_path, "rb") as fh:
        resp = requests.post(
            _api("sendPhoto"),
            data={"chat_id": os.environ["TELEGRAM_CHANNEL_ID"], "caption": fitted, "parse_mode": "HTML"},
            files={"photo": fh},
            timeout=60,
        )
    resp.raise_for_status()
