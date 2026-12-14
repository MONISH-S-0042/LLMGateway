# tests/api/test_redis_outage.py

import pytest

from tests.api.helpers import ADMIN, redis_down

LIMITS = [{"rpm_limit": 5}, {"token_limit": 1000}, {"monthly_budget_usd": 5}]
IDS = ["request-limit", "token-quota", "budget"]


@pytest.mark.parametrize("limits", LIMITS, ids=IDS)
async def test_a_fail_closed_key_gets_a_503_when_redis_is_down(gw, limits):
    created = await gw.create_key(**limits)  # fail_open is false unless asked for
    async with redis_down(gw):
        response = await gw.chat(created["key"])
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "limits_unavailable"
    assert gw.fake_stats["requests"] == 0  # the provider was never contacted
    [row] = await gw.usage_rows()
    assert (row.http_status, row.error_code) == (503, "limits_unavailable")


@pytest.mark.parametrize("limits", LIMITS, ids=IDS)
async def test_a_fail_open_key_is_served_without_limits_during_an_outage(gw, limits):
    created = await gw.create_key(fail_open=True, **limits)
    async with redis_down(gw):
        response = await gw.chat(created["key"])
    assert response.status_code == 200
    assert not any(name.startswith("x-ratelimit") for name in response.headers)
    [row] = await gw.usage_rows()
    assert (row.status, row.http_status, row.cost_micro_usd) == ("success", 200, 42)  # still logged


async def test_a_key_without_limits_does_not_need_redis(gw):
    created = await gw.create_key()
    async with redis_down(gw):
        response = await gw.chat(created["key"])
    assert response.status_code == 200


async def test_admin_changes_still_work_when_redis_is_down(gw):
    created = await gw.create_key()
    async with redis_down(gw):
        revoked = await gw.client.post(f"/admin/keys/{created['id']}/revoke", headers=ADMIN)
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"


async def test_limits_work_again_after_the_outage(gw):
    created = await gw.create_key(rpm_limit=1)
    async with redis_down(gw):
        assert (await gw.chat(created["key"])).status_code == 503
    assert (await gw.chat(created["key"])).status_code == 200
    assert (await gw.chat(created["key"])).status_code == 429
