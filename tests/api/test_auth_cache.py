# tests/api/test_auth_cache.py

import json

import pytest

from app.config import get_settings
from app.security import hash_key
from tests.api.helpers import ADMIN, redis_down


@pytest.fixture
def cache_on(monkeypatch):
    # the test environment switches the cache off; these tests switch it on again
    monkeypatch.setattr(get_settings(), "auth_cache_ttl_seconds", 60)


def cache_key(secret: str) -> str:
    return f"auth:{hash_key(secret)}"


async def test_the_first_request_caches_the_key_and_stores_no_secret(gw, cache_on):
    created = await gw.create_key(rpm_limit=100, allowed_models=["groq/fast"])
    secret = created["key"]
    assert await gw.redis.exists(cache_key(secret)) == 0
    assert (await gw.chat(secret)).status_code == 200

    raw = await gw.redis.get(cache_key(secret))
    stored = json.loads(raw)
    assert stored["caller"]["key_id"] == created["id"]
    assert stored["caller"]["allowed_models"] == ["groq/fast"]
    assert stored["caller"]["rpm_limit"] == 100
    assert stored["expires_at"] is None
    assert secret not in raw  # the entry is filed under the hash and holds no secret
    assert 55 <= await gw.redis.ttl(cache_key(secret)) <= 60


async def test_cached_keys_skip_the_database_until_the_entry_goes(gw, cache_on):
    created = await gw.create_key()
    secret = created["key"]
    assert (await gw.chat(secret)).status_code == 200  # fills the cache
    await gw.sql("update virtual_keys set rpm_limit = 1 where id = :id", id=created["id"])
    for _ in range(2):
        assert (await gw.chat(secret)).status_code == 200  # still the old settings: no limit

    await gw.redis.delete(cache_key(secret))
    assert (await gw.chat(secret)).status_code == 200  # reads the new setting: first in the window
    assert (await gw.chat(secret)).status_code == 429


async def test_revoking_clears_the_cache_at_once(gw, cache_on):
    created = await gw.create_key()
    assert (await gw.chat(created["key"])).status_code == 200
    assert await gw.redis.exists(cache_key(created["key"])) == 1
    await gw.client.post(f"/admin/keys/{created['id']}/revoke", headers=ADMIN)
    assert await gw.redis.exists(cache_key(created["key"])) == 0
    assert (await gw.chat(created["key"])).status_code == 401


async def test_patching_clears_the_cache_at_once(gw, cache_on):
    created = await gw.create_key()
    assert (await gw.chat(created["key"], model="groq/smart")).status_code == 200
    patched = await gw.client.patch(
        f"/admin/keys/{created['id']}", json={"allowed_models": ["groq/fast"]}, headers=ADMIN
    )
    assert patched.status_code == 200
    assert (await gw.chat(created["key"], model="groq/smart")).status_code == 403


async def test_unknown_and_revoked_keys_are_never_cached(gw, cache_on):
    await gw.chat("gw-doesnotexist")
    created = await gw.create_key()
    await gw.client.post(f"/admin/keys/{created['id']}/revoke", headers=ADMIN)
    await gw.chat(created["key"])
    assert await gw.redis_keys("auth:*") == []


async def test_with_the_cache_switched_off_nothing_is_stored(gw):
    created = await gw.create_key()
    await gw.chat(created["key"])
    assert await gw.redis_keys("auth:*") == []


async def test_authentication_falls_back_to_postgres_when_redis_is_down(gw, cache_on):
    created = await gw.create_key()  # no limits, so the request itself needs no Redis
    async with redis_down(gw):
        response = await gw.chat(created["key"])
    assert response.status_code == 200
