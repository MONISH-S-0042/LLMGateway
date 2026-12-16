# tests/api/test_admin_models.py
#
# GET /admin/models had no tests, and the hand-written list in test_admin.py
# (test_every_admin_route_is_protected) only knows the routes somebody remembered to add.
# These tests cover the new route and look for protection on every route the app really has.

from tests.api.helpers import ADMIN, bearer
from tests.route_list import app_routes

# ---------- GET /admin/models ----------


async def test_it_lists_the_providers_models_and_aliases_that_were_loaded(gw):
    response = await gw.client.get("/admin/models", headers=ADMIN)
    assert response.status_code == 200
    body = response.json()

    assert body["providers"] == ["gemini", "groq"]  # sorted, so the order never changes
    assert [m["id"] for m in body["models"]] == [
        "groq/fast",
        "groq/smart",
        "gemini/lite",
        "gemini/big",
    ]
    assert [a["name"] for a in body["aliases"]] == ["fast", "auto"]


async def test_a_model_is_shown_with_its_prices_and_fallbacks(gw):
    body = (await gw.client.get("/admin/models", headers=ADMIN)).json()
    fast = next(m for m in body["models"] if m["id"] == "groq/fast")
    assert fast == {
        "id": "groq/fast",
        "provider": "groq",
        "upstream_model": "fast-up",
        "input_usd_per_million": 1.0,
        "output_usd_per_million": 2.0,
        "cached_input_usd_per_million": 0.4,
        "timeout_seconds": None,
        "fallbacks": ["groq/smart", "gemini/lite"],
    }


async def test_an_alias_is_shown_with_its_routing_rules(gw):
    body = (await gw.client.get("/admin/models", headers=ADMIN)).json()
    auto = next(a for a in body["aliases"] if a["name"] == "auto")
    assert auto["default"] == "groq/fast"
    assert auto["rules"] == [
        {
            "use": "gemini/big",
            "prompt_tokens_over": None,
            "has_images": True,
            "has_tools": None,
            "wants_json": None,
        },
        {
            "use": "groq/smart",
            "prompt_tokens_over": 100,
            "has_images": None,
            "has_tools": None,
            "wants_json": None,
        },
    ]


async def test_a_provider_without_an_api_key_is_not_listed(gw):
    gw.app.state.providers = {"groq": gw.app.state.providers["groq"]}  # no Gemini this time
    body = (await gw.client.get("/admin/models", headers=ADMIN)).json()
    assert body["providers"] == ["groq"]
    assert len(body["models"]) == 4  # the catalog itself is unchanged: only providers differ


async def test_a_gateway_key_cannot_read_it(gw):
    key = (await gw.create_key())["key"]
    response = await gw.client.get("/admin/models", headers=bearer(key))
    assert response.status_code == 401


# ---------- protection, found from the app itself ----------


def protected_paths() -> list[tuple[str, str]]:
    # every (method, path) the app exposes under /admin, plus /metrics
    return sorted(
        (method, path.replace("{key_id}", "1"))
        for method, path in app_routes()
        if path.startswith("/admin") or path == "/metrics"
    )


def test_the_app_really_has_the_admin_routes_this_test_expects():
    # guards the guard: if route discovery ever returned nothing, the next test would pass for free
    paths = {path for _, path in protected_paths()}
    assert {"/admin/teams", "/admin/keys", "/admin/usage", "/admin/cache", "/admin/models"} <= paths
    assert "/metrics" in paths


async def test_no_admin_route_answers_without_the_admin_key(gw):
    for method, path in protected_paths():
        response = await gw.client.request(method, path, json={})
        assert response.status_code == 401, f"{method} {path} is not protected"
