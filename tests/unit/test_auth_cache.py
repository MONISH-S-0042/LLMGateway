# tests/unit/test_auth_cache.py

import json
import time
from dataclasses import asdict

import pytest

from app.auth import Caller, _caller_from_cache


def make_caller(**overrides) -> Caller:
    values = {
        "key_id": 7,
        "key_name": "k",
        "team_id": 1,
        "team_name": "t",
        "allowed_models": None,
        "rpm_limit": 60,
        "token_limit": None,
        "token_window_minutes": 360,
        "monthly_budget_micro_usd": 5_000_000,
        "fail_open": False,
    }
    values.update(overrides)
    return Caller(**values)


def stored(caller: Caller, expires_at=None) -> str:
    return json.dumps({"caller": asdict(caller), "expires_at": expires_at})


def test_a_caller_survives_the_round_trip_through_json():
    caller = make_caller(allowed_models=("groq/a", "gemini/b"))
    assert _caller_from_cache(stored(caller)) == caller  # the tuple is restored from a JSON list


def test_a_key_without_a_model_list_stays_unrestricted():
    assert _caller_from_cache(stored(make_caller())).allowed_models is None


def test_an_expired_entry_is_ignored():
    assert _caller_from_cache(stored(make_caller(), expires_at=time.time() - 1)) is None


def test_an_entry_that_has_not_expired_is_used():
    caller = make_caller()
    assert _caller_from_cache(stored(caller, expires_at=time.time() + 60)) == caller


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        "[]",
        "null",
        '{"caller": {"key_id": 1}, "expires_at": null}',
    ],
    ids=["garbage", "empty-object", "list", "null", "missing-fields"],
)
def test_a_damaged_entry_is_treated_as_a_cache_miss(raw):
    assert _caller_from_cache(raw) is None
