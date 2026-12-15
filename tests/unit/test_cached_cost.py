# tests/unit/test_cached_cost.py

import pytest

from app.config import ModelEntry
from app.costs import cost_micro_usd
from app.schemas import Usage


def make_entry(cached_price: float | None = 0.165) -> ModelEntry:
    return ModelEntry(
        id="groq/gpt-oss-120b",
        provider="groq",
        upstream_model="openai/gpt-oss-120b",
        input_usd_per_million=0.33,
        output_usd_per_million=0.71,
        cached_input_usd_per_million=cached_price,
    )


def test_the_worked_example_from_groqs_docs():
    # 4,641 prompt tokens, 4,608 of them cached, 1,817 output tokens
    entry = make_entry()
    # 33 x 0.33 + 4,608 x 0.165 + 1,817 x 0.71 = 10.89 + 760.32 + 1,290.07 = 2,061.28
    assert cost_micro_usd(entry, 4641, 1817, 6458, cached_tokens=4608) == 2062
    # the same request priced as if nothing was cached: 1,531.53 + 1,290.07 = 2,821.6
    assert cost_micro_usd(entry, 4641, 1817, 6458) == 2822


def test_without_a_cached_price_cached_tokens_cost_the_full_input_price():
    entry = make_entry(cached_price=None)
    # 1,000 x 0.33 + 10 x 0.71 = 337.1, whatever part of the prompt was cached
    assert cost_micro_usd(entry, 1000, 10, 1010, cached_tokens=800) == 338
    assert cost_micro_usd(entry, 1000, 10, 1010) == 338


def test_thinking_tokens_and_cached_tokens_together():
    # output = max(20, 1,520 - 1,000) = 520
    # 400 x 0.33 + 600 x 0.165 + 520 x 0.71 = 132 + 99 + 369.2 = 600.2
    assert cost_micro_usd(make_entry(), 1000, 20, 1520, cached_tokens=600) == 601


def test_rounding_happens_once_on_the_total():
    # 2 x 0.33 + 1 x 0.165 = 0.825, which rounds up to 1 (rounding each part up would give 2)
    assert cost_micro_usd(make_entry(), 3, 0, None, cached_tokens=1) == 1


@pytest.mark.parametrize(
    ("cached", "expected"),
    [
        (5000, 165),  # more than the prompt: treated as the whole prompt, 1,000 x 0.165
        (-5, 330),  # negative: treated as none, 1,000 x 0.33
        (None, 330),
    ],
)
def test_cached_tokens_are_kept_within_the_prompt(cached, expected):
    assert cost_micro_usd(make_entry(), 1000, 0, None, cached_tokens=cached) == expected


def usage_with(details, prompt: int = 100) -> Usage:
    return Usage.model_validate(
        {
            "prompt_tokens": prompt,
            "completion_tokens": 5,
            "total_tokens": prompt + 5,
            "prompt_tokens_details": details,
        }
    )


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"cached_tokens": 64}, 64),
        ({"cached_tokens": 0}, 0),
        ({"cached_tokens": 500}, 100),  # more than the prompt: kept within it
        ({"cached_tokens": -3}, 0),
        ({"cached_tokens": None}, 0),
        ({"cached_tokens": True}, 0),
        ({"cached_tokens": 64.0}, 0),
        ({}, 0),
        ("garbage", 0),
        (None, 0),
    ],
)
def test_cached_tokens_are_read_defensively(details, expected):
    assert usage_with(details).cached_tokens == expected


def test_usage_without_details_has_no_cached_tokens():
    assert Usage(prompt_tokens=10, completion_tokens=2, total_tokens=12).cached_tokens == 0
