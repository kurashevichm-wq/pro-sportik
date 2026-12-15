# -*- coding: utf-8 -*-
"""Gemini REST client with model fallback chains and thinking mode."""
import json
import logging
import os
import re

import requests

from config import (
    GEMINI_TIMEOUT_DEEP, GEMINI_TIMEOUT_FAST, MODEL_DEEP_CHAIN, MODEL_FAST_CHAIN,
    THINKING_BUDGET_DEEP, THINKING_BUDGET_FAST,
)

log = logging.getLogger("gemini")
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# Status codes after which the next model in the chain is tried.
FALLBACK_STATUSES = {403, 404, 429, 500, 502, 503, 504}


class GeminiError(RuntimeError):
    pass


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


def _post(model: str, prompt: str, budget, timeout: int, temperature: float):
    gen_cfg = {"temperature": temperature, "responseMimeType": "application/json"}
    if budget is not None:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": budget}
    payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": gen_cfg}
    return requests.post(
        API_URL.format(model=model),
        params={"key": os.environ["AI_API_KEY"]},
        json=payload,
        timeout=timeout,
    )


def call_json(prompt: str, tier: str = "fast", temperature: float = 0.3):
    """Returns (parsed_json, model_name). tier: 'fast' (Flash) or 'deep' (Pro/Flash + Thinking)."""
    if tier == "deep":
        chain, budget, timeout = MODEL_DEEP_CHAIN, THINKING_BUDGET_DEEP, GEMINI_TIMEOUT_DEEP
    else:
        chain, budget, timeout = MODEL_FAST_CHAIN, THINKING_BUDGET_FAST, GEMINI_TIMEOUT_FAST

    errors = []
    for model in chain:
        current_budget = budget
        for attempt in range(2):
            try:
                resp = _post(model, prompt, current_budget, timeout, temperature)
            except requests.RequestException as exc:
                errors.append(f"{model}: {type(exc).__name__}")
                break
            if resp.status_code == 200:
                try:
                    body = resp.json()
                    parts = body["candidates"][0]["content"]["parts"]
                    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                    return _extract_json(text), model
                except (KeyError, IndexError, ValueError) as exc:
                    errors.append(f"{model}: bad response ({exc})")
                    break
            if resp.status_code == 400 and current_budget is not None and "thinking" in resp.text.lower():
                current_budget = None  # model does not accept thinkingConfig -> retry once without it
                continue
            errors.append(f"{model}: HTTP {resp.status_code}")
            if resp.status_code not in FALLBACK_STATUSES:
                raise GeminiError(f"{model}: fatal HTTP {resp.status_code}: {resp.text[:240]}")
            break
    raise GeminiError("All Gemini models failed: " + "; ".join(errors))
