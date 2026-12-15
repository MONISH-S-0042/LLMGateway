# tests/unit/test_cache.py

import json
import re
import time

import pytest

from app.cache import (
    CACHE_VERSION,
    StreamRecorder,
    age_seconds,
    cache_key,
    decide,
    get_entry,
    purge,
    put_entry,
    response_entry,
)
from app.schemas import ChatCompletionRequest
from tests.unit.fakes import FakeRedis


def make_request(**overrides) -> ChatCompletionRequest:
    data = {
        "model": "groq/fast",
        "messages": [{"role": "user", "content": "What is 2+2?"}],
        "temperature": 0,
    }
    data.update(overrides)
    return ChatCompletionRequest.model_validate(data)


def key_for(request, team_id: int = 3, model_id: str = "groq/fast") -> str:
    return cache_key(team_id, model_id, request)


# ---------- the policy ----------


@pytest.mark.parametrize(
    ("enabled", "overrides", "header", "expected"),
    [
        (True, {}, None, "use"),
        (True, {"temperature": 0.0}, None, "use"),
        (True, {"n": 1}, None, "use"),
        (True, {}, "use", "use"),
        (True, {}, "something-else", "use"),
        (True, {}, "bypass", "bypass"),
        (True, {}, "  BYPASS ", "bypass"),
        (False, {}, None, None),
        (False, {}, "bypass", None),
        (True, {"temperature": None}, None, None),
        (True, {"temperature": 0.7}, None, None),
        (True, {"temperature": 0.7}, "bypass", None),
        (True, {"n": 2}, None, None),
    ],
)
def test_decide(enabled, overrides, header, expected):
    assert decide(enabled, make_request(**overrides), header) == expected


# ---------- the key ----------


def test_the_key_has_the_team_prefix_and_a_sha256_fingerprint():
    assert re.fullmatch(r"cache:3:[0-9a-f]{64}", key_for(make_request()))


def test_the_same_request_always_gives_the_same_key():
    assert key_for(make_request()) == key_for(make_request())


def test_field_order_does_not_matter():
    data = {
        "model": "groq/fast",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0,
        "foo": 1,
        "bar": 2,
    }
    reordered = dict(reversed(list(data.items())))
    first = ChatCompletionRequest.model_validate(data)
    second = ChatCompletionRequest.model_validate(reordered)
    assert key_for(first) == key_for(second)


def test_an_alias_and_the_real_model_name_share_a_key():
    assert key_for(make_request(model="fast")) == key_for(make_request(model="groq/fast"))


def test_fields_that_never_change_the_answer_are_ignored():
    plain = key_for(make_request())
    assert key_for(make_request(user="alice")) == plain
    assert key_for(make_request(user="bob", metadata={"trace": "x"})) == plain


@pytest.mark.parametrize(
    "overrides",
    [
        {"messages": [{"role": "user", "content": "What is 3+3?"}]},
        {
            "messages": [
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": "What is 2+2?"},
            ]
        },
        {"top_p": 0.5},
        {"max_tokens": 50},
        {"seed": 7},
        {"stop": ["\n"]},
        {"stream": True},
        {"reasoning_effort": "high"},
    ],
    ids=["question", "system-prompt", "top_p", "max_tokens", "seed", "stop", "stream", "extra"],
)
def test_anything_that_can_change_the_answer_changes_the_key(overrides):
    assert key_for(make_request(**overrides)) != key_for(make_request())


def test_team_and_model_are_part_of_the_key():
    request = make_request()
    assert key_for(request, team_id=4) != key_for(request)
    assert key_for(request, team_id=4).startswith("cache:4:")
    assert key_for(request, model_id="groq/smart") != key_for(request)


def test_earlier_turns_of_a_conversation_matter():
    booking = [
        {"role": "user", "content": "Book a flight"},
        {"role": "assistant", "content": "Shall I proceed?"},
        {"role": "user", "content": "Yes"},
    ]
    chat = [
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello"},
        {"role": "user", "content": "Yes"},
    ]
    assert key_for(make_request(messages=booking)) != key_for(make_request(messages=chat))


# ---------- what gets stored ----------


def answer(finish_reason="stop", choices=1) -> dict:
    return {
        "id": "x",
        "model": "groq/fast",
        "choices": [
            {
                "index": i,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": finish_reason,
            }
            for i in range(choices)
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    }


ENTRY_ARGS = {
    "model": "groq/fast",
    "provider": "groq",
    "upstream_model": "fast-up",
    "cost_micro_usd": 8,
}


def test_a_complete_answer_becomes_an_entry():
    entry = response_entry(answer(), **ENTRY_ARGS)
    assert entry is not None
    assert (entry["v"], entry["stream"], entry["body"]) == (CACHE_VERSION, False, answer())
    assert (entry["model"], entry["provider"], entry["cost_micro_usd"]) == ("groq/fast", "groq", 8)
    assert abs(entry["stored_at"] - time.time()) < 5


@pytest.mark.parametrize(
    "body",
    [answer("length"), answer(None), answer(choices=2), answer(choices=0)],
    ids=["truncated", "no-reason", "two-choices", "no-choices"],
)
def test_an_incomplete_answer_is_not_stored(body):
    assert response_entry(body, **ENTRY_ARGS) is None


def chunks(finish="stop", usage=True) -> list[dict]:
    out = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hi"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
    ]
    if usage:
        out.append(
            {
                "choices": [],
                "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            }
        )
    return out


def record(items, max_bytes: int = 10_000) -> StreamRecorder:
    recorder = StreamRecorder(max_bytes)
    for chunk in items:
        recorder.add(chunk)
    return recorder


def test_a_clean_stream_becomes_an_entry():
    entry = record(chunks()).entry(**ENTRY_ARGS)
    assert entry is not None
    assert (entry["stream"], entry["chunks"], entry["cost_micro_usd"]) == (True, chunks(), 8)


@pytest.mark.parametrize(
    "items",
    [chunks(finish="length"), chunks(usage=False), []],
    ids=["truncated", "no-usage", "empty"],
)
def test_an_incomplete_stream_is_not_stored(items):
    assert record(items).entry(**ENTRY_ARGS) is None


def test_a_failed_stream_is_dropped_and_forgotten():
    recorder = record(chunks()[:1])
    recorder.fail()
    recorder.add(chunks()[1])
    assert recorder.chunks == []
    assert recorder.entry(**ENTRY_ARGS) is None


def test_the_size_cap_is_exact():
    total = sum(len(json.dumps(c, separators=(",", ":"))) for c in chunks())
    assert record(chunks(), max_bytes=total).entry(**ENTRY_ARGS) is not None
    too_big = record(chunks(), max_bytes=total - 1)
    assert too_big.entry(**ENTRY_ARGS) is None
    assert too_big.chunks == []  # the memory was released


# ---------- Redis helpers ----------


def stored_entry() -> dict:
    return {"v": CACHE_VERSION, "stream": False, "body": {"x": 1}, "stored_at": time.time()}


async def test_an_entry_round_trips_through_redis():
    redis = FakeRedis()
    assert await put_entry(redis, "cache:1:abc", stored_entry(), 3600, 10_000) is True
    assert redis.ttls["cache:1:abc"] == 3600
    loaded = await get_entry(redis, "cache:1:abc")
    assert loaded is not None
    assert loaded["body"] == {"x": 1}


async def test_a_missing_entry_is_none():
    assert await get_entry(FakeRedis(), "cache:1:nothing") is None


async def test_an_entry_over_the_size_cap_is_not_stored():
    redis = FakeRedis()
    assert await put_entry(redis, "cache:1:abc", stored_entry(), 3600, 10) is False
    assert redis.data == {}


async def test_the_size_cap_counts_bytes_not_characters():
    entry = {"v": CACHE_VERSION, "stream": False, "body": {"t": "é" * 60}}
    payload = json.dumps(entry, separators=(",", ":"), ensure_ascii=False)
    assert len(payload) < len(payload.encode("utf-8"))
    assert await put_entry(FakeRedis(), "cache:1:a", entry, 60, len(payload)) is False
    assert await put_entry(FakeRedis(), "cache:1:a", entry, 60, len(payload.encode())) is True


async def test_a_redis_outage_is_never_an_error():
    redis = FakeRedis(fail=True)
    assert await put_entry(redis, "cache:1:abc", stored_entry(), 3600, 10_000) is False
    assert await get_entry(redis, "cache:1:abc") is None


@pytest.mark.parametrize(
    "raw",
    ["not json", "[]", "null", '{"v": 999}', '{"stream": false}'],
    ids=["garbage", "list", "null", "wrong-version", "no-version"],
)
async def test_a_damaged_entry_reads_as_a_miss(raw):
    redis = FakeRedis()
    redis.data["cache:1:abc"] = raw
    assert await get_entry(redis, "cache:1:abc") is None


async def test_purge_removes_one_team_or_everything_but_only_cache_keys():
    redis = FakeRedis()
    redis.data = {
        "cache:1:a": "x",
        "cache:1:b": "x",
        "cache:10:a": "x",
        "cache:2:a": "x",
        "budget:1:2026-12": "5",
    }
    assert await purge(redis, 1) == 2  # team 10 is not team 1
    assert sorted(redis.data) == ["budget:1:2026-12", "cache:10:a", "cache:2:a"]
    assert await purge(redis) == 2
    assert redis.data == {"budget:1:2026-12": "5"}


async def test_purge_handles_more_keys_than_one_batch():
    redis = FakeRedis()
    redis.data = {f"cache:5:{i}": "x" for i in range(1200)}
    assert await purge(redis, 5) == 1200
    assert redis.data == {}


def test_age_is_counted_in_whole_seconds_and_never_negative():
    assert 119 <= age_seconds({"stored_at": time.time() - 120}) <= 121
    assert age_seconds({"stored_at": time.time() + 500}) == 0
    assert age_seconds({}) == 0
