import math

from app.config import ModelEntry


def cost_micro_usd(
    entry: ModelEntry,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    total_tokens: int | None = None,
) -> int:
    prompt = prompt_tokens or 0
    completion = completion_tokens or 0
    if total_tokens is not None:
        completion = max(completion, total_tokens - prompt)
    micro = (
        prompt * entry.input_usd_per_million + completion * entry.output_usd_per_million
    )
    return math.ceil(round(micro, 6))
