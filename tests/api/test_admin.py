# tests/api/test_admin.py

from datetime import UTC, datetime, timedelta

import pytest

from app.security import hash_key
from tests.api.helpers import ADMIN, ADMIN_KEY, bearer

# ---------- the admin key ----------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/admin/teams"),
        ("POST", "/admin/teams"),
        ("GET", "/admin/keys"),
        ("POST", "/admin/keys"),
        ("PATCH", "/admin/keys/1"),
        ("POST", "/admin/keys/1/revoke"),
        ("GET", "/admin/usage"),
    ],
)
async def test_every_admin_route_is_protected(gw, method, path):
    response = await gw.client.request(method, path, json={})
    assert response.status_code == 401  # and the key check comes before any validation


async def test_only_the_admin_key_opens_admin_routes(gw):
    virtual_key = (await gw.create_key())["key"]
    bad_headers = [
        {"Authorization": "Bearer wrong"},
        {"Authorization": ADMIN_KEY},  # the right key without the word Bearer
        bearer(virtual_key),  # a virtual key must never open admin routes
    ]
    for headers in bad_headers:
        response = await gw.client.get("/admin/teams", headers=headers)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_api_key"
    assert (await gw.client.get("/admin/teams", headers=ADMIN)).status_code == 200


# ---------- teams ----------


async def test_create_team(gw):
    response = await gw.client.post("/admin/teams", json={"name": "rag-app"}, headers=ADMIN)
    assert response.status_code == 201
    body = response.json()
    assert body["id"] == 1  # the identity counter is reset for every test
    assert (body["name"], body["key_count"]) == ("rag-app", 0)
    assert body["created_at"]


async def test_duplicate_team_name_is_a_conflict(gw):
    await gw.create_team("same")
    response = await gw.client.post("/admin/teams", json={"name": "same"}, headers=ADMIN)
    assert response.status_code == 409
    assert response.json()["error"]["param"] == "name"
    teams = (await gw.client.get("/admin/teams", headers=ADMIN)).json()
    assert len(teams) == 1  # the failed insert left nothing behind


@pytest.mark.parametrize("name", ["", "x" * 101])
async def test_team_name_length_is_validated(gw, name):
    response = await gw.client.post("/admin/teams", json={"name": name}, headers=ADMIN)
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "name"


async def test_team_list_counts_keys(gw):
    await gw.create_key()
    await gw.create_key(name="second")
    await gw.create_team("other")
    teams = (await gw.client.get("/admin/teams", headers=ADMIN)).json()
    assert [(t["name"], t["key_count"]) for t in teams] == [("test-team", 2), ("other", 0)]


# ---------- creating keys ----------


async def test_the_full_key_is_shown_once_and_never_listed(gw):
    created = await gw.create_key(name="prod")
    assert created["key"].startswith("gw-")
    assert len(created["key"]) == 46
    assert created["key_prefix"] == created["key"][:8]
    assert created["status"] == "active"

    listed = (await gw.client.get("/admin/keys", headers=ADMIN)).json()
    assert len(listed) == 1
    assert "key" not in listed[0]  # no field holds the secret
    assert created["key"] not in str(listed)
    assert listed[0]["key_prefix"] == created["key_prefix"]


async def test_only_the_hash_is_stored(gw):
    created = await gw.create_key()
    row = await gw.row("select * from virtual_keys where id = :id", id=created["id"])
    assert row["key_hash"] == hash_key(created["key"])
    assert created["key"] not in str(row)  # the secret is in no column at all


async def test_new_key_defaults(gw):
    created = await gw.create_key()
    assert created["allowed_models"] is None
    assert created["rpm_limit"] is None
    assert created["token_limit"] is None
    assert created["token_window_minutes"] is None  # None means "use the server default"
    assert created["monthly_budget_micro_usd"] is None
    assert created["monthly_budget_usd"] is None
    assert created["fail_open"] is False
    assert created["expires_at"] is None
    assert created["revoked_at"] is None


async def test_create_key_with_every_option(gw):
    created = await gw.create_key(
        allowed_models=["groq/fast"],
        rpm_limit=60,
        token_limit=150000,
        token_window_minutes=120,
        monthly_budget_usd=5,
        fail_open=True,
        expires_in_days=30,
    )
    assert created["allowed_models"] == ["groq/fast"]
    assert created["rpm_limit"] == 60
    assert created["token_limit"] == 150000
    assert created["token_window_minutes"] == 120
    assert created["monthly_budget_micro_usd"] == 5_000_000
    assert created["monthly_budget_usd"] == 5.0
    assert created["fail_open"] is True
    remaining = datetime.fromisoformat(created["expires_at"]) - datetime.now(UTC)
    assert timedelta(days=29, hours=23) < remaining < timedelta(days=30, minutes=1)


@pytest.mark.parametrize(
    ("dollars", "micro"),
    [(0.1, 100_000), (2.5, 2_500_000), (0.0000001, 1)],  # a dust amount rounds up to 1, never 0
)
async def test_budget_is_converted_to_micro_dollars(gw, dollars, micro):
    created = await gw.create_key(monthly_budget_usd=dollars)
    assert created["monthly_budget_micro_usd"] == micro


async def test_key_for_a_missing_team_is_not_found(gw):
    response = await gw.client.post(
        "/admin/keys", json={"team_id": 999, "name": "k"}, headers=ADMIN
    )
    assert response.status_code == 404
    assert response.json()["error"]["param"] == "team_id"


@pytest.mark.parametrize(
    ("fields", "param"),
    [
        ({"name": ""}, "name"),
        ({"allowed_models": []}, "allowed_models"),
        ({"allowed_models": ["nope"]}, "allowed_models"),
        ({"allowed_models": ["auto"]}, "allowed_models"),  # aliases are not models
        ({"rpm_limit": 0}, "rpm_limit"),
        ({"token_limit": -1}, "token_limit"),
        ({"token_window_minutes": 0}, "token_window_minutes"),
        ({"token_window_minutes": 43201}, "token_window_minutes"),
        ({"monthly_budget_usd": 0}, "monthly_budget_usd"),
        ({"expires_in_days": 0}, "expires_in_days"),
    ],
)
async def test_invalid_key_options_are_rejected(gw, fields, param):
    team = await gw.create_team()
    body = {"team_id": team["id"], "name": "k"} | fields
    response = await gw.client.post("/admin/keys", json=body, headers=ADMIN)
    assert response.status_code == 400
    assert response.json()["error"]["param"] == param
    assert (await gw.client.get("/admin/keys", headers=ADMIN)).json() == []  # nothing was created


# ---------- listing ----------


async def test_keys_can_be_filtered_by_team(gw):
    await gw.create_key(name="a")
    other = await gw.create_team("other")
    await gw.create_key(team_id=other["id"], name="b")
    everything = (await gw.client.get("/admin/keys", headers=ADMIN)).json()
    assert [k["name"] for k in everything] == ["a", "b"]
    filtered = (await gw.client.get(f"/admin/keys?team_id={other['id']}", headers=ADMIN)).json()
    assert [k["name"] for k in filtered] == ["b"]


async def test_an_expired_key_is_listed_as_expired(gw):
    created = await gw.create_key()
    await gw.sql(
        "update virtual_keys set expires_at = now() - interval '1 minute' where id = :id",
        id=created["id"],
    )
    listed = (await gw.client.get("/admin/keys", headers=ADMIN)).json()
    assert listed[0]["status"] == "expired"


# ---------- updating ----------


async def patch(gw, key_id, body):
    return await gw.client.patch(f"/admin/keys/{key_id}", json=body, headers=ADMIN)


async def test_patch_changes_only_what_is_sent(gw):
    created = await gw.create_key(rpm_limit=60, token_limit=1000, fail_open=True)
    response = await patch(gw, created["id"], {"rpm_limit": 100})
    assert response.status_code == 200
    body = response.json()
    assert body["rpm_limit"] == 100
    assert body["token_limit"] == 1000  # untouched
    assert body["fail_open"] is True  # untouched


async def test_patch_null_clears_a_limit_but_an_empty_patch_changes_nothing(gw):
    created = await gw.create_key(rpm_limit=60, token_limit=1000)
    cleared = (await patch(gw, created["id"], {"rpm_limit": None})).json()
    assert cleared["rpm_limit"] is None
    assert cleared["token_limit"] == 1000
    unchanged = (await patch(gw, created["id"], {})).json()
    assert (unchanged["rpm_limit"], unchanged["token_limit"]) == (None, 1000)


async def test_patch_converts_the_budget_and_can_clear_it(gw):
    created = await gw.create_key()
    body = (await patch(gw, created["id"], {"monthly_budget_usd": 2.5})).json()
    assert body["monthly_budget_micro_usd"] == 2_500_000
    body = (await patch(gw, created["id"], {"monthly_budget_usd": None})).json()
    assert body["monthly_budget_micro_usd"] is None


async def test_patch_can_change_models_window_and_fail_open(gw):
    created = await gw.create_key()
    body = (
        await patch(
            gw,
            created["id"],
            {"allowed_models": ["groq/smart"], "token_window_minutes": 90, "fail_open": True},
        )
    ).json()
    assert body["allowed_models"] == ["groq/smart"]
    assert body["token_window_minutes"] == 90
    assert body["fail_open"] is True


async def test_patch_ignores_fields_it_does_not_know(gw):
    created = await gw.create_key(rpm_limit=5)
    response = await patch(
        gw, created["id"], {"key_hash": "evil", "revoked_at": None, "rpm_limit": 6}
    )
    assert response.status_code == 200
    row = await gw.row("select key_hash from virtual_keys where id = :id", id=created["id"])
    assert row["key_hash"] == hash_key(created["key"])  # the hash cannot be changed through the API
    assert response.json()["rpm_limit"] == 6


@pytest.mark.parametrize(
    ("body", "param"),
    [
        ({"fail_open": None}, "fail_open"),
        ({"rpm_limit": 0}, "rpm_limit"),
        ({"token_window_minutes": 50000}, "token_window_minutes"),
        ({"allowed_models": ["nope"]}, "allowed_models"),
    ],
)
async def test_invalid_patches_are_rejected_and_change_nothing(gw, body, param):
    created = await gw.create_key(rpm_limit=5)
    response = await patch(gw, created["id"], body)
    assert response.status_code == 400
    assert response.json()["error"]["param"] == param
    listed = (await gw.client.get("/admin/keys", headers=ADMIN)).json()
    assert listed[0]["rpm_limit"] == 5


async def test_patching_a_missing_key_is_not_found(gw):
    assert (await patch(gw, 999, {})).status_code == 404


# ---------- revoking ----------


async def test_revoke(gw):
    created = await gw.create_key()
    first = await gw.client.post(f"/admin/keys/{created['id']}/revoke", headers=ADMIN)
    assert first.status_code == 200
    assert first.json()["status"] == "revoked"
    revoked_at = first.json()["revoked_at"]
    assert revoked_at

    second = await gw.client.post(f"/admin/keys/{created['id']}/revoke", headers=ADMIN)
    assert second.json()["revoked_at"] == revoked_at  # revoking again keeps the first time


async def test_revoking_a_missing_key_is_not_found(gw):
    response = await gw.client.post("/admin/keys/999/revoke", headers=ADMIN)
    assert response.status_code == 404


async def test_a_revoked_key_cannot_be_patched(gw):
    created = await gw.create_key(rpm_limit=5)
    await gw.client.post(f"/admin/keys/{created['id']}/revoke", headers=ADMIN)
    response = await patch(gw, created["id"], {"rpm_limit": 10})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["param"] == "key_id"
    assert "expired or revoked" in error["message"]
    listed = (await gw.client.get("/admin/keys", headers=ADMIN)).json()
    assert listed[0]["rpm_limit"] == 5  # nothing changed


async def test_an_expired_key_cannot_be_patched(gw):
    created = await gw.create_key(rpm_limit=5)
    await gw.sql(
        "update virtual_keys set expires_at = now() - interval '1 minute' where id = :id",
        id=created["id"],
    )
    response = await patch(gw, created["id"], {"rpm_limit": 10})
    assert response.status_code == 400
    listed = (await gw.client.get("/admin/keys", headers=ADMIN)).json()
    assert (listed[0]["status"], listed[0]["rpm_limit"]) == ("expired", 5)


async def test_an_active_key_can_still_be_patched_after_other_keys_were_revoked(gw):
    revoked = await gw.create_key(name="old")
    await gw.client.post(f"/admin/keys/{revoked['id']}/revoke", headers=ADMIN)
    active = await gw.create_key(name="new", rpm_limit=5)
    assert (await patch(gw, active["id"], {"rpm_limit": 10})).status_code == 200
