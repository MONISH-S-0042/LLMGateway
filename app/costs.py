import math

from app.config import ModelEntry


def cost_micro_usd(
    entry: ModelEntry, prompt_tokens: int | None, completion_tokens: int | None
) -> int:
    micro = (prompt_tokens or 0) * entry.input_usd_per_million + (
        completion_tokens or 0
    ) * entry.output_usd_per_million
    return math.ceil(round(micro, 6))
