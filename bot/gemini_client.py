# -*- coding: utf-8 -*-
"""Gemini REST client with model fallback chains, Thinking mode, and live Google Search Grounding."""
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
    When use_search=True, first tries live Google Search Grounding (tools: [{"google_search": {}}]);
    if the key's free quota or model rejects google_search (429/400/403), cleanly falls back to standard call.
    """
    if tier == "deep":
        chain, budget, timeout = MODEL_DEEP_CHAIN, THINKING_BUDGET_DEEP, GEMINI_TIMEOUT_DEEP
    else:
        chain, budget, timeout = MODEL_FAST_CHAIN, THINKING_BUDGET_FAST, GEMINI_TIMEOUT_FAST

    errors = []
    search_modes = [True, False] if use_search else [False]

    for with_search in search_modes:
        for model in chain:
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

                if resp.status_code == 400 and current_budget is not None and "thinking" in resp.text.lower():
                    current_budget = None
                    continue

                errors.append(f"{model}({'search' if with_search else 'std'}): HTTP {resp.status_code}")
                if resp.status_code not in FALLBACK_STATUSES:
                    if with_search:
                        break  # try next model or fall back to non-search
                    raise GeminiError(f"{model}: fatal HTTP {resp.status_code}: {resp.text[:240]}")
                break

        if with_search:
            log.info("Google Search Grounding unavailable on current quota/models — falling back cleanly to standard call.")

    raise GeminiError("All Gemini models failed: " + "; ".join(errors))
