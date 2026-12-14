# tests/api/test_limits.py


async def age_entries(gw, key_id: int, seconds: int, count: int = 1) -> None:
    # move the oldest recorded requests back in time, as if they had happened `seconds` ago
    key = f"rl:{key_id}:rpm"
    members = await gw.redis.zrange(key, 0, count - 1)
    now_ms = await gw.redis_now_ms()
    for member in members:
        await gw.redis.zadd(key, {member: now_ms - seconds * 1000}, xx=True)


# ---------- request limit ----------


async def test_requests_over_the_limit_get_a_429(gw):
    created = await gw.create_key(rpm_limit=3)
    for expected_remaining in (2, 1, 0):
        response = await gw.chat(created["key"])
        assert response.status_code == 200
        assert response.headers["x-ratelimit-limit-requests"] == "3"
        assert response.headers["x-ratelimit-remaining-requests"] == str(expected_remaining)
        assert response.headers["x-ratelimit-reset-requests"].endswith("s")

    blocked = await gw.chat(created["key"])
    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert (error["type"], error["code"]) == ("rate_limit_error", "rate_limit_exceeded")
    assert "3 requests per minute" in error["message"]
    assert 1 <= int(blocked.headers["retry-after"]) <= 60
    assert blocked.headers["x-ratelimit-remaining-requests"] == "0"
    assert gw.fake_stats["requests"] == 3  # the blocked request never reached the provider


async def test_blocked_requests_are_recorded_and_do_not_extend_the_window(gw):
    created = await gw.create_key(rpm_limit=2)
    for _ in range(4):
        await gw.chat_settled(created["key"])  # wait for each record before the next request
    rows = await gw.usage_rows()
    assert [(r.http_status, r.error_code) for r in rows] == [
        (200, None),
        (200, None),
        (429, "rate_limit_exceeded"),
        (429, "rate_limit_exceeded"),
    ]
    assert await gw.redis.zcard(f"rl:{created['id']}:rpm") == 2  # rejected requests are not stored


async def test_the_limit_belongs_to_one_key(gw):
    limited = await gw.create_key(rpm_limit=1)
    other = await gw.create_key(rpm_limit=1, name="other")
    assert (await gw.chat(limited["key"])).status_code == 200
    assert (await gw.chat(limited["key"])).status_code == 429
    assert (await gw.chat(other["key"])).status_code == 200


async def test_a_key_without_a_request_limit_uses_no_window(gw):
    created = await gw.create_key()
    for _ in range(5):
        assert (await gw.chat(created["key"])).status_code == 200
    assert await gw.redis_keys(f"rl:{created['id']}:rpm*") == []


async def test_failed_requests_count_against_the_limit(gw):
    created = await gw.create_key(rpm_limit=2)
    assert (await gw.chat(created["key"], model="nope")).status_code == 404
    assert (await gw.chat(created["key"], model="nope")).status_code == 404
    assert (await gw.chat(created["key"])).status_code == 429


async def test_streamed_responses_carry_the_limit_headers_too(gw):
    created = await gw.create_key(rpm_limit=5)
    response = await gw.chat(created["key"], stream=True)
    assert response.status_code == 200
    assert response.headers["x-ratelimit-limit-requests"] == "5"
    assert response.headers["x-ratelimit-remaining-requests"] == "4"


async def test_old_requests_leave_the_window_one_at_a_time(gw):
    created = await gw.create_key(rpm_limit=3)
    for _ in range(3):
        await gw.chat(created["key"])
    assert (await gw.chat(created["key"])).status_code == 429

    await age_entries(gw, created["id"], seconds=61)  # the oldest request is now 61 s old
    assert (await gw.chat(created["key"])).status_code == 200  # exactly one slot opened
    assert (await gw.chat(created["key"])).status_code == 429  # and it is full again


async def test_retry_after_tells_when_the_oldest_request_leaves(gw):
    created = await gw.create_key(rpm_limit=2)
    await gw.chat(created["key"])
    await gw.chat(created["key"])
    await age_entries(gw, created["id"], seconds=45)
    blocked = await gw.chat(created["key"])
    assert blocked.status_code == 429
    assert 14 <= int(blocked.headers["retry-after"]) <= 16  # 45 s old, so about 15 s to go


# ---------- token quota ----------


async def test_the_token_quota_blocks_once_it_is_used_up(gw):
    created = await gw.create_key(token_limit=100, token_window_minutes=10)
    remaining = []
    for _ in range(5):  # each request uses 22 tokens, so 110 in total
        response = await gw.chat_settled(created["key"])
        assert response.status_code == 200
        assert response.headers["x-ratelimit-limit-tokens"] == "100"
        remaining.append(response.headers["x-ratelimit-remaining-tokens"])
    assert remaining == ["78", "56", "34", "12", "0"]  # the figure includes the request itself

    blocked = await gw.chat(created["key"])
    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert (error["type"], error["code"]) == ("rate_limit_error", "token_quota_exceeded")
    assert "100 tokens per 10 minutes" in error["message"]
    assert 0 < int(blocked.headers["retry-after"]) <= 600
    assert gw.fake_stats["requests"] == 5


async def test_token_counts_are_kept_in_buckets_that_add_up(gw):
    created = await gw.create_key(token_limit=1000, token_window_minutes=10)
    for _ in range(3):
        await gw.chat_settled(created["key"])
    keys = await gw.redis_keys(f"rl:{created['id']}:tok:*")
    assert 1 <= len(keys) <= 2  # one bucket, or two if a minute boundary was crossed
    assert sum([int(await gw.redis.get(key)) for key in keys]) == 66  # 3 x 22 tokens
    for key in keys:
        assert 600 < await gw.redis.ttl(key) <= 660  # (10 buckets + 1) x 60 s


async def test_the_default_window_is_six_hours(gw):
    created = await gw.create_key(token_limit=1000)  # no window of its own
    assert created["token_window_minutes"] is None
    await gw.chat_settled(created["key"])
    [key] = await gw.redis_keys(f"rl:{created['id']}:tok:*")
    assert 21900 < await gw.redis.ttl(key) <= 21960  # (60 buckets + 1) x 360 s


async def test_old_usage_ages_out_of_the_window(gw):
    created = await gw.create_key(token_limit=50, token_window_minutes=10)
    for _ in range(3):  # 22, 44, then 66 tokens: over the limit of 50
        await gw.chat_settled(created["key"])
    assert (await gw.chat(created["key"])).status_code == 429

    for key in await gw.redis_keys(f"rl:{created['id']}:tok:*"):
        bucket = int(key.rsplit(":", 1)[1])
        await gw.redis.rename(key, f"rl:{created['id']}:tok:{bucket - 20}")  # 20 minutes ago
    assert (await gw.chat(created["key"])).status_code == 200


async def test_streamed_requests_count_towards_the_quota(gw):
    gw.set_fake(tokens_out=3)
    created = await gw.create_key(token_limit=1000, token_window_minutes=10)
    await gw.chat_settled(created["key"], stream=True)
    keys = await gw.redis_keys(f"rl:{created['id']}:tok:*")
    assert sum([int(await gw.redis.get(key)) for key in keys]) == 5  # 2 prompt + 3 completion
