# tests/api/test_models_list.py

from tests.api.helpers import bearer


async def listed_ids(gw, key) -> list[str]:
    response = await gw.client.get("/v1/models", headers=bearer(key))
    assert response.status_code == 200
    return [model["id"] for model in response.json()["data"]]


async def test_an_unrestricted_key_sees_every_model_and_alias(gw):
    created = await gw.create_key()
    response = await gw.client.get("/v1/models", headers=bearer(created["key"]))
    body = response.json()
    assert body["object"] == "list"
    assert [m["id"] for m in body["data"]] == [
        "groq/fast",
        "groq/smart",
        "gemini/lite",
        "gemini/big",
        "fast",
        "auto",
    ]
    owners = {m["id"]: m["owned_by"] for m in body["data"]}
    assert owners["groq/fast"] == "groq"
    assert owners["gemini/big"] == "gemini"
    assert owners["auto"] == "gateway"
    assert body["data"][0] == {
        "id": "groq/fast",
        "object": "model",
        "created": 0,
        "owned_by": "groq",
    }


async def test_a_restricted_key_sees_only_its_models_and_the_aliases_it_can_use(gw):
    only_smart = await gw.create_key(allowed_models=["groq/smart"])
    assert await listed_ids(gw, only_smart["key"]) == [
        "groq/smart"
    ]  # both aliases default to groq/fast

    only_fast = await gw.create_key(allowed_models=["groq/fast"], name="second")
    assert await listed_ids(gw, only_fast["key"]) == ["groq/fast", "fast", "auto"]


async def test_models_of_a_provider_that_is_not_registered_are_hidden(gw):
    gw.app.state.providers = {"groq": gw.app.state.providers["groq"]}  # no Gemini this time
    created = await gw.create_key()
    assert await listed_ids(gw, created["key"]) == ["groq/fast", "groq/smart", "fast", "auto"]
