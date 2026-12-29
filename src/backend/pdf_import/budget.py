"""What a repair may spend, and what it has spent: the model's list price times the tokens it reports."""

from __future__ import annotations

import os

MODEL = "gemini-4-neon"
# USD per million tokens, Gemini API list price from 12 January 2027, used from launch (Alan, 2026-12-27).
# Thinking is billed as output.
INPUT_USD, CACHED_USD, OUTPUT_USD = 3.75, 0.15, 15.00
# Kept back so that the agent can always hand in its file (Alan, 2026-12-17).
WRAP_RESERVE_USD = 0.50
# The high-reasoning test runs took 341 s per dollar at the median, at the prices above (17 runs, 2026-12).
SECONDS_PER_USD = 340


def expected_cost(budget_usd: float) -> float:
    return budget_usd / 2


def expected_seconds(budget_usd: float) -> int:
    return round(expected_cost(budget_usd) * SECONDS_PER_USD)


def max_seconds() -> int:
    return int(os.getenv("PDF_IMPORT_MAX_WALL_SECONDS", "3600"))


def cost_usd(usage) -> float:
    """One reply's cost, from its usage metadata. Cached tokens are part of the prompt count."""
    if usage is None:
        return 0.0
    cached = usage.cached_content_token_count or 0
    prompt = (usage.prompt_token_count or 0) + (getattr(usage, "tool_use_prompt_token_count", None) or 0)
    output = (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
    return ((prompt - cached) * INPUT_USD + cached * CACHED_USD + output * OUTPUT_USD) / 1e6
