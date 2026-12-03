from __future__ import annotations

import logging

from yadro.config import Price
from yadro.llm.base import Usage

log = logging.getLogger(__name__)
_warned: set[str] = set()


def llm_cost(prices: dict[str, Price], model: str, usage: Usage) -> float:
    """USD for one call. Cached prompt tokens are billed at the cached rate, thinking as output."""
    price = prices.get(model)
    if price is None:
        if model not in _warned:
            log.warning("no price for model %s in settings.yaml; its cost is recorded as 0", model)
            _warned.add(model)
        return 0.0
    cached = min(usage.cached_tokens, usage.tokens_in)
    cached_rate = price.cached_input if price.cached_input is not None else price.input
    cost = ((usage.tokens_in - cached) * price.input + cached * cached_rate
            + (usage.tokens_out + usage.thinking_tokens) * price.output) / 1_000_000
    return round(cost, 8)


def minutes_cost(prices: dict[str, Price], model: str, seconds: float) -> float:
    price = prices.get(model)
    if price is None or price.per_minute is None:
        return 0.0
    return round(price.per_minute * seconds / 60.0, 8)
