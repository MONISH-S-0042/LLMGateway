# tests/unit/test_limits_math.py

from datetime import UTC, datetime

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.auth import Caller
from app.errors import LimitsUnavailableError
from app.limits import (
    QuotaInfo,
    RateLimitInfo,
    _bucket_layout,
    _month_key,
    check_budget,
    check_request_limit,
    check_token_quota,
)


def make_caller(**overrides) -> Caller:
    values = {
        "key_id": 7,
        "key_name": "k",
        "team_id": 1,
        "team_name": "t",
        "allowed_models": None,
        "rpm_limit": None,
        "token_limit": None,
        "token_window_minutes": 360,
        "monthly_budget_micro_usd": None,
        "fail_open": False,
    }
    values.update(overrides)
    return Caller(**values)


# ---------- token window layout ----------


@pytest.mark.parametrize(
    ("window_minutes", "bucket_seconds", "num_buckets"),
    [
        (1, 60, 1),
        (10, 60, 10),
        (60, 60, 60),
        (61, 120, 31),
        (100, 120, 50),
        (360, 360, 60),
        (1440, 1440, 60),
        (43200, 43200, 60),
    ],
)
def test_bucket_layout_examples(window_minutes, bucket_seconds, num_buckets):
    assert _bucket_layout(window_minutes) == (bucket_seconds, num_buckets)


def test_layout_always_covers_the_window_with_at_most_60_buckets():
    for window in range(1, 43201, 7):
        bucket_seconds, num_buckets = _bucket_layout(window)
        bucket_minutes = bucket_seconds // 60
        assert num_buckets <= 60  # memory per key stays small
        assert bucket_minutes * num_buckets >= window  # the whole window is covered
        assert (
            bucket_minutes * num_buckets - window < bucket_minutes
        )  # by less than one bucket extra


# ---------- headers and keys ----------


def test_request_limit_headers():
    info = RateLimitInfo(limit=60, remaining=59, reset_seconds=30)
    assert info.headers() == {
        "X-RateLimit-Limit-Requests": "60",
        "X-RateLimit-Remaining-Requests": "59",
        "X-RateLimit-Reset-Requests": "30s",
    }


def test_token_quota_headers():
    assert QuotaInfo(limit=150000, remaining=5000).headers() == {
        "X-RateLimit-Limit-Tokens": "150000",
        "X-RateLimit-Remaining-Tokens": "5000",
    }


def test_month_key_changes_with_the_month():
    december = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    january = datetime(2027, 1, 1, 0, 1, tzinfo=UTC)
    assert _month_key(3, december) == "budget:3:2026-12"
    assert _month_key(3, january) == "budget:3:2027-01"  # a new key means a fresh counter
    assert _month_key(4, december) != _month_key(3, december)  # keys do not share counters


# ---------- keys without limits never touch Redis ----------


async def test_no_limits_means_no_redis_calls():
    caller = make_caller()
    assert await check_request_limit(None, caller) is None
    assert await check_token_quota(None, caller) is None
    assert await check_budget(None, None, caller) is None  # None would crash if it were used


# ---------- what happens when Redis is down ----------


class BrokenRedis:
    # every Redis command fails, whatever its name
    def __getattr__(self, name):
        async def fail(*args, **kwargs):
            raise RedisConnectionError("redis is down")

        return fail


CHECKS = [
    pytest.param(lambda r, c: check_request_limit(r, c), {"rpm_limit": 5}, id="request-limit"),
    pytest.param(lambda r, c: check_token_quota(r, c), {"token_limit": 1000}, id="token-quota"),
    pytest.param(
        lambda r, c: check_budget(r, None, c), {"monthly_budget_micro_usd": 500}, id="budget"
    ),
]


@pytest.mark.parametrize(("check", "limits"), CHECKS)
async def test_a_fail_closed_key_is_refused_when_redis_is_down(check, limits):
    with pytest.raises(LimitsUnavailableError) as info:
        await check(BrokenRedis(), make_caller(**limits))
    assert info.value.status_code == 503


@pytest.mark.parametrize(("check", "limits"), CHECKS)
async def test_a_fail_open_key_goes_through_when_redis_is_down(check, limits):
    assert await check(BrokenRedis(), make_caller(fail_open=True, **limits)) is None
