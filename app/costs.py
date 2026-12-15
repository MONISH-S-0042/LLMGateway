import math

from app.config import ModelEntry


def cost_micro_usd(
    entry: ModelEntry,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    total_tokens: int | None = None,
    cached_tokens: int | None = 0,
) -> int:
    prompt = prompt_tokens or 0
    completion = completion_tokens or 0
    if total_tokens is not None:
        completion = max(completion, total_tokens - prompt)
    cached = max(0, min(cached_tokens or 0, prompt))
    cached_price = entry.cached_input_usd_per_million
    if cached_price is None:
        cached_price = entry.input_usd_per_million
    micro = (
        (prompt - cached) * entry.input_usd_per_million
        + cached * cached_price
        + completion * entry.output_usd_per_million
    )
    return math.ceil(round(micro, 6))
