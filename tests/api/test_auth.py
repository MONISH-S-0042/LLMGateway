# tests/api/test_auth.py

import pytest

from tests.api.helpers import ADMIN, bearer


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        ({}, "Missing or malformed API key"),
        ({"Authorization": "Basic abc"}, "Missing or malformed API key"),
        ({"Authorization": "Bearer"}, "Missing or malformed API key"),
        ({"Authorization": "Bearer sk-not-ours"}, "Missing or malformed API key"),
        ({"Authorization": "Bearer gw-doesnotexist"}, "Invalid API key"),
        (ADMIN, "Missing or malformed API key"),  # the admin key never works on /v1
    ],
    ids=["no-header", "basic-scheme", "empty-token", "foreign-key", "unknown-key", "admin-key"],
)
async def test_bad_credentials_are_a_401(gw, headers, message):
    response = await gw.client.get("/v1/models", headers=headers)
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["type"] == "authentication_error"
    assert error["code"] == "invalid_api_key"
    assert error["message"] == message


async def test_a_valid_key_is_accepted(gw):
    created = await gw.create_key()
    response = await gw.client.get("/v1/models", headers=bearer(created["key"]))
    assert response.status_code == 200


async def test_the_scheme_is_case_insensitive(gw):
    created = await gw.create_key()
    headers = {"Authorization": f"bearer {created['key']}"}
    assert (await gw.client.get("/v1/models", headers=headers)).status_code == 200


async def test_a_revoked_key_stops_working_at_once(gw):
    created = await gw.create_key()
    assert (await gw.client.get("/v1/models", headers=bearer(created["key"]))).status_code == 200
    await gw.client.post(f"/admin/keys/{created['id']}/revoke", headers=ADMIN)
    response = await gw.client.get("/v1/models", headers=bearer(created["key"]))
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Invalid API key"


async def test_an_expired_key_stops_working(gw):
    created = await gw.create_key(expires_in_days=30)
    assert (await gw.client.get("/v1/models", headers=bearer(created["key"]))).status_code == 200
    await gw.sql(
        "update virtual_keys set expires_at = now() - interval '1 second' where id = :id",
        id=created["id"],
    )
    assert (await gw.client.get("/v1/models", headers=bearer(created["key"]))).status_code == 401


async def test_one_keys_secret_does_not_open_another_key(gw):
    first = await gw.create_key(name="first")
    second = await gw.create_key(name="second")
    assert first["key"] != second["key"]
    await gw.client.post(f"/admin/keys/{first['id']}/revoke", headers=ADMIN)
    assert (await gw.client.get("/v1/models", headers=bearer(second["key"]))).status_code == 200


async def test_authentication_comes_before_validation(gw):
    response = await gw.client.post(
        "/v1/chat/completions", json={"model": "x", "messages": [], "temperature": 5}
    )
    assert response.status_code == 401  # not a 400 about the bad body


async def test_failed_authentication_writes_no_usage_record(gw):
    await gw.client.get("/v1/models", headers=bearer("gw-doesnotexist"))
    await gw.chat("gw-doesnotexist")
    assert await gw.usage_rows() == []  # there is no key to attribute the request to


async def test_a_restricted_key_is_refused_other_models_and_the_attempt_is_logged(gw):
    created = await gw.create_key(allowed_models=["groq/fast"])
    response = await gw.chat(created["key"], model="groq/smart")
    assert response.status_code == 403
    error = response.json()["error"]
    assert (error["code"], error["param"]) == ("permission_denied", "model")
    assert gw.fake_stats["requests"] == 0  # the provider was never contacted

    [row] = await gw.usage_rows()
    assert (row.status, row.http_status, row.error_code) == ("error", 403, "permission_denied")
    assert (row.key_id, row.model, row.requested_model) == (
        created["id"],
        "groq/smart",
        "groq/smart",
    )
