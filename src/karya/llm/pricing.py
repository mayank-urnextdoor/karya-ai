"""Approximate cost accounting for runs.

Prices are USD per million tokens, taken from Anthropic's published list prices for
first-party API usage as of November 2026. They are estimates for budgeting and
dashboards, not billing records; check https://www.anthropic.com/pricing and override
with :func:`register_price` if they change or if you use a cloud marketplace.
Cache writes are estimated at 1.25x the input price (5-minute cache).
"""

from __future__ import annotations

from dataclasses import dataclass

from karya.llm.base import Usage

__all__ = ["ModelPrice", "estimate_cost", "price_for", "register_price"]


@dataclass(frozen=True)
class ModelPrice:
    input: float
    output: float
    cache_read: float
    cache_write: float


_PRICES: dict[str, ModelPrice] = {
    "claude-sonnet-5-5": ModelPrice(input=2.00, output=10.00, cache_read=0.10, cache_write=2.50),
    "claude-opus-5-5": ModelPrice(input=4.00, output=20.00, cache_read=0.20, cache_write=5.00),
}


def register_price(model: str, price: ModelPrice) -> None:
    _PRICES[model] = price


def price_for(model: str) -> ModelPrice | None:
    return _PRICES.get(model)


def estimate_cost(model: str, usage: Usage) -> float:
    """Estimated USD cost of one call; 0.0 for unknown models (e.g. the scripted provider)."""
    price = price_for(model)
    if price is None:
        return 0.0
    total = (
        usage.input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_read_input_tokens * price.cache_read
        + usage.cache_creation_input_tokens * price.cache_write
    )
    return round(total / 1_000_000, 6)
