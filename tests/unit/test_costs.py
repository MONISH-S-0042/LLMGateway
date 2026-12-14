# tests/unit/test_costs.py

import pytest

from app.config import ModelEntry
from app.costs import cost_micro_usd


def make_entry(input_price: float, output_price: float) -> ModelEntry:
    # a throwaway catalog entry with the given prices (USD per million tokens)
    return ModelEntry(
        id="test/model",
        provider="groq",
        upstream_model="model",
        input_usd_per_million=input_price,
        output_usd_per_million=output_price,
    )


PRICED = make_entry(0.17, 0.36)  # the gpt-oss-20b prices used in the examples


@pytest.mark.parametrize(
    ("prompt", "completion", "total", "expected"),
    [
        (79, 348, None, 139),  # 13.43 + 125.28 = 138.71, rounded up
        (79, 348, 427, 139),  # total equals prompt + completion, same answer
        (1, 0, None, 1),  # 0.17 rounds up to 1: nothing is ever free
        (0, 0, None, 0),  # no tokens, no cost
        (None, None, None, 0),  # usage missing entirely
        (42, 305, 2502, 893),  # thinking tokens: output = 2502 - 42 = 2460, billed
        (10, 5, 12, 4),  # a total smaller than the parts is ignored: 1.7 + 1.8 = 3.5
    ],
)
def test_cost_examples(prompt, completion, total, expected):
    # each row above is one test case, with the reasoning in its comment
    assert cost_micro_usd(PRICED, prompt, completion, total) == expected


def test_float_noise_does_not_cause_an_extra_microdollar():
    entry = make_entry(0.07, 0)  # 100 * 0.07 is 7.000000000000001 in floating point
    assert cost_micro_usd(entry, 100, 0) == 7  # without round(), ceil() would give 8


def test_unpriced_model_costs_nothing():
    entry = make_entry(0, 0)  # a model with no prices configured
    assert cost_micro_usd(entry, 1000, 1000) == 0
