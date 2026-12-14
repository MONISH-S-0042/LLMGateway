# tests/unit/test_routing.py

import pytest

from app.auth import Caller
from app.config import AliasEntry, AliasRule, ModelEntry
from app.errors import ModelNotFoundError, PermissionDeniedError
from app.routing import describe, resolve_model
from app.schemas import ChatCompletionRequest

# a small catalog of our own, so these tests do not depend on your models.toml
GROQ = ModelEntry(id="groq/a", provider="groq", upstream_model="a")
GEMINI = ModelEntry(id="gemini/b", provider="gemini", upstream_model="b")
CATALOG = {model.id: model for model in (GROQ, GEMINI)}
ALIASES = {
    "fast": AliasEntry(name="fast", default="groq/a"),
    "auto": AliasEntry(
        name="auto",
        default="groq/a",
        rules=[
            AliasRule(use="gemini/b", has_images=True),
            AliasRule(use="gemini/b", prompt_tokens_over=100),
        ],
    ),
    "strict": AliasEntry(
        name="strict",
        default="groq/a",
        rules=[AliasRule(use="gemini/b", has_tools=True, wants_json=True)],  # both must hold
    ),
}
BOTH = {"groq": object(), "gemini": object()}  # stand-ins: only the keys are checked
IMAGE_PART = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
TOOLS = [{"type": "function", "function": {"name": "lookup"}}]


def make_caller(allowed=None) -> Caller:
    return Caller(
        key_id=1,
        key_name="k",
        team_id=1,
        team_name="t",
        allowed_models=allowed,
        rpm_limit=None,
        token_limit=None,
        token_window_minutes=360,
        monthly_budget_micro_usd=None,
        fail_open=False,
    )


def make_body(model, content="hi", **extra) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model=model, messages=[{"role": "user", "content": content}], **extra
    )


def resolve(model, *, content="hi", caller=None, providers=BOTH, **extra) -> str:
    body = make_body(model, content, **extra)
    return resolve_model(body, CATALOG, ALIASES, providers, caller or make_caller()).id


# ---------- describing a request ----------


def test_prompt_size_is_estimated_at_four_characters_per_token():
    assert describe(make_body("m", "x" * 400)).prompt_tokens == 100


def test_all_messages_are_added_up():
    body = ChatCompletionRequest(
        model="m",
        messages=[
            {"role": "system", "content": "abcd" * 2},
            {"role": "user", "content": "abcd" * 2},
        ],
    )
    assert describe(body).prompt_tokens == 4  # 16 characters


def test_text_parts_are_counted_and_images_are_flagged():
    features = describe(make_body("m", [{"type": "text", "text": "abcd" * 10}, IMAGE_PART]))
    assert features.prompt_tokens == 10  # 40 characters of text; the image adds none
    assert features.has_images is True


def test_plain_text_has_no_images():
    assert describe(make_body("m", "hello")).has_images is False


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, False),
        ({"tools": []}, False),
        ({"tools": TOOLS}, True),
    ],
    ids=["absent", "empty", "present"],
)
def test_tool_detection(extra, expected):
    assert describe(make_body("m", **extra)).has_tools is expected


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, False),
        ({"response_format": {"type": "text"}}, False),
        ({"response_format": {"type": "json_object"}}, True),
        ({"response_format": {"type": "json_schema", "json_schema": {}}}, True),
        ({"response_format": "json"}, False),  # not a dict, so ignored
    ],
    ids=["absent", "text", "json_object", "json_schema", "not-a-dict"],
)
def test_json_mode_detection(extra, expected):
    assert describe(make_body("m", **extra)).wants_json is expected


# ---------- real model names ----------


def test_a_real_model_passes_through():
    assert resolve("groq/a") == "groq/a"


def test_an_unknown_model_is_not_found():
    with pytest.raises(ModelNotFoundError) as info:
        resolve("nope")
    assert info.value.param == "model"


def test_a_real_model_the_key_may_not_use_is_forbidden():
    with pytest.raises(PermissionDeniedError):
        resolve("gemini/b", caller=make_caller(("groq/a",)))


def test_a_real_model_without_a_registered_provider_is_not_available():
    with pytest.raises(ModelNotFoundError, match="not available"):
        resolve("gemini/b", providers={"groq": object()})


# ---------- aliases ----------


def test_alias_without_rules_uses_its_default():
    assert resolve("fast") == "groq/a"


def test_alias_default_for_a_plain_request():
    assert resolve("auto") == "groq/a"


def test_image_rule_picks_the_other_model():
    assert (
        resolve("auto", content=[{"type": "text", "text": "what is this?"}, IMAGE_PART])
        == "gemini/b"
    )


def test_size_rule_has_an_exact_boundary():
    assert resolve("auto", content="x" * 400) == "groq/a"  # 100 tokens is not "over 100"
    assert resolve("auto", content="x" * 404) == "gemini/b"  # 101 tokens is


def test_all_conditions_of_a_rule_must_hold():
    assert resolve("strict", tools=TOOLS) == "groq/a"  # tools only
    assert resolve("strict", response_format={"type": "json_object"}) == "groq/a"  # json only
    assert resolve("strict", tools=TOOLS, response_format={"type": "json_object"}) == "gemini/b"


def test_a_rule_model_the_key_may_not_use_is_skipped():
    caller = make_caller(("groq/a",))
    assert resolve("auto", content=[IMAGE_PART], caller=caller) == "groq/a"  # falls to the default


def test_alias_with_nothing_allowed_is_forbidden():
    with pytest.raises(PermissionDeniedError, match="fast"):
        resolve("fast", caller=make_caller(("gemini/b",)))


def test_a_rule_model_without_a_provider_is_skipped():
    assert resolve("auto", content=[IMAGE_PART], providers={"groq": object()}) == "groq/a"


def test_alias_with_no_registered_provider_is_not_found():
    with pytest.raises(ModelNotFoundError, match="fast"):
        resolve("fast", providers={"gemini": object()})


# ---------- the key's allow-list ----------


def test_a_key_without_a_list_may_use_everything():
    caller = make_caller(None)
    assert caller.allows("groq/a") and caller.allows("anything/else")


def test_a_key_with_a_list_may_only_use_those_models():
    caller = make_caller(("groq/a",))
    assert caller.allows("groq/a")
    assert not caller.allows("gemini/b")


def test_check_model_raises_a_403_for_a_forbidden_model():
    with pytest.raises(PermissionDeniedError) as info:
        make_caller(("groq/a",)).check_model("gemini/b")
    assert info.value.status_code == 403
    assert info.value.param == "model"
