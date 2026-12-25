# -*- coding: utf-8 -*-
"""
Gemini REST client (v2.1) with:
  - Model fallback chains + Thinking mode + live Google Search Grounding.
  - Smart health/cooldown cache (`data/gemini_health.json`):
    if a model (e.g. gemini-3.1-pro-preview) or `google_search` hits HTTP 429 / 403 / 404,
    records a 12-hour cooldown so subsequent calls immediately route to working models without wasted 429s.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import requests

from config import (
    GEMINI_COOLDOWN_HOURS, GEMINI_HEALTH_FILE, GEMINI_TIMEOUT_DEEP, GEMINI_TIMEOUT_FAST,
    MODEL_DEEP_CHAIN, MODEL_FAST_CHAIN, THINKING_BUDGET_DEEP, THINKING_BUDGET_FAST,
)

log = logging.getLogger("gemini")
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
FALLBACK_STATUSES = {403, 404, 429, 500, 502, 503, 504}
COOLDOWN_STATUSES = {403, 404, 429}


class GeminiError(RuntimeError):
    pass


def _load_health() -> dict:
    if GEMINI_HEALTH_FILE.exists():
        try:
            data = json.loads(GEMINI_HEALTH_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return {"cooldowns": {}}


def _save_health(health: dict) -> None:
    try:
        GEMINI_HEALTH_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = GEMINI_HEALTH_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(health, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, GEMINI_HEALTH_FILE)
    except OSError as exc:
        log.warning("Failed to save gemini_health.json: %s", exc)


def _is_in_cooldown(health: dict, key: str, now_utc: datetime) -> bool:
    entry = (health.get("cooldowns") or {}).get(key)
    if not entry:
        return False
    until_str = entry.get("cooldown_until")
    if not until_str:
        return False
    try:
        until = datetime.fromisoformat(until_str.replace("Z", "+00:00")).astimezone(timezone.utc)
        return now_utc < until
    except ValueError:
        return False


def _mark_cooldown(health: dict, key: str, status_code: int, reason: str, now_utc: datetime) -> None:
    until = now_utc + timedelta(hours=GEMINI_COOLDOWN_HOURS)
    health.setdefault("cooldowns", {})[key] = {
        "status": status_code,
        "reason": (reason or "")[:160],
        "cooldown_until": until.isoformat(timespec="seconds"),
    }
    _save_health(health)
    log.info("Gemini health cache: set %dh cooldown for '%s' (HTTP %s).", GEMINI_COOLDOWN_HOURS, key, status_code)


def _extract_json(text: str):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            return json.loads(match.group(0))
        raise


def _post(model: str, prompt: str, budget, timeout: int, temperature: float, with_search: bool):
    gen_cfg = {"temperature": temperature}
    # Gemini REST API often rejects responseMimeType='application/json' combined with google_search tool
    if not with_search:
        gen_cfg["responseMimeType"] = "application/json"
    if budget is not None:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": budget}
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }
    if with_search:
        payload["tools"] = [{"google_search": {}}]
    return requests.post(
        API_URL.format(model=model),
        params={"key": os.environ["AI_API_KEY"]},
        json=payload,
        timeout=timeout,
    )


def call_json(prompt: str, tier: str = "fast", temperature: float = 0.3, use_search: bool = False):
    """
    Returns (parsed_json, model_label).
    Consults `data/gemini_health.json` to skip models / `google_search` currently in 12h cooldown.
    """
    if tier == "deep":
        chain, budget, timeout = MODEL_DEEP_CHAIN, THINKING_BUDGET_DEEP, GEMINI_TIMEOUT_DEEP
    else:
        chain, budget, timeout = MODEL_FAST_CHAIN, THINKING_BUDGET_FAST, GEMINI_TIMEOUT_FAST

    now_utc = datetime.now(timezone.utc)
    health = _load_health()

    active_chain = [m for m in chain if not _is_in_cooldown(health, f"model:{m}", now_utc)]
    if not active_chain:
        # Emergency fallback if every model happened to enter cooldown
        log.warning("All models in '%s' chain are in cooldown — trying full chain anyway.", tier)
        active_chain = list(chain)

    search_cooled = _is_in_cooldown(health, "tool:google_search", now_utc)
    if use_search and not search_cooled:
        search_modes = [True, False]
    else:
        if use_search and search_cooled:
            log.info("Gemini health cache: google_search in 12h cooldown — skipping directly to standard call.")
        search_modes = [False]

    errors = []

    for with_search in search_modes:
        search_quota_failures = 0
        for model in active_chain:
            current_budget = budget
            for _ in range(2):
                try:
                    resp = _post(model, prompt, current_budget, timeout, temperature, with_search)
                except requests.RequestException as exc:
                    errors.append(f"{model}({'search' if with_search else 'std'}): {type(exc).__name__}")
                    break

                if resp.status_code == 200:
                    try:
                        body = resp.json()
                        parts = body["candidates"][0]["content"]["parts"]
                        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                        parsed = _extract_json(text)
                        label = f"{model}+google_search" if with_search else model
                        return parsed, label
                    except (KeyError, IndexError, ValueError) as exc:
                        errors.append(f"{model}: bad JSON ({exc})")
                        break

                body_snip = (resp.text or "")[:160].replace("\n", " ")
                if resp.status_code == 400 and current_budget is not None and "thinking" in body_snip.lower():
                    current_budget = None
                    continue

                errors.append(f"{model}({'search' if with_search else 'std'}): HTTP {resp.status_code}")

                if resp.status_code in COOLDOWN_STATUSES:
                    if with_search:
                        search_quota_failures += 1
                    else:
                        _mark_cooldown(health, f"model:{model}", resp.status_code, body_snip, now_utc)

                if resp.status_code not in FALLBACK_STATUSES:
                    if with_search:
                        break
                    raise GeminiError(f"{model}: fatal HTTP {resp.status_code}: {body_snip}")
                break

        if with_search:
            if search_quota_failures > 0:
                _mark_cooldown(
                    health, "tool:google_search", 429,
                    f"google_search failed on {search_quota_failures} model(s)", now_utc,
                )
            log.info("Google Search Grounding unavailable — falling back cleanly to standard call.")

    raise GeminiError("All Gemini models failed: " + "; ".join(errors))
