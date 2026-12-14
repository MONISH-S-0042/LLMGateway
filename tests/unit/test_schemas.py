# tests/unit/test_schemas.py

import pytest
from pydantic import ValidationError

from app.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    ErrorBody,
    ErrorResponse,
    ModelList,
    ModelObject,
    Usage,
)

MESSAGES = [{"role": "user", "content": "hi"}]


# ---------- request ----------


def test_minimal_request_and_defaults():
    request = ChatCompletionRequest(model="m", messages=MESSAGES)
    assert request.stream is False
    assert request.model_dump(exclude_unset=True) == {"model": "m", "messages": MESSAGES}


def test_unknown_fields_are_kept_and_forwarded():
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    request = ChatCompletionRequest(
        model="m", messages=MESSAGES, tools=tools, response_format={"type": "json_object"}
    )
    assert request.model_extra["tools"] == tools
    sent = request.model_dump(exclude_unset=True)
    assert sent["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(
    "bad",
    [
        {"messages": []},
        {"messages": [{"role": "banana", "content": "hi"}]},
        {"temperature": -0.1},
        {"temperature": 2.1},
        {"top_p": 1.1},
        {"max_tokens": 0},
        {"max_completion_tokens": 0},
        {"n": 0},
    ],
    ids=[
        "no-messages",
        "bad-role",
        "temp-low",
        "temp-high",
        "top-p",
        "max-tokens",
        "max-completion",
        "n",
    ],
)
def test_invalid_requests_are_rejected(bad):
    fields = {"model": "m", "messages": MESSAGES} | bad  # the bad value replaces or adds a field
    with pytest.raises(ValidationError):
        ChatCompletionRequest(**fields)


def test_a_request_needs_a_model():
    with pytest.raises(ValidationError):
        ChatCompletionRequest(messages=MESSAGES)


@pytest.mark.parametrize(
    "field", [{"temperature": 0}, {"temperature": 2}, {"top_p": 0}, {"top_p": 1}]
)
def test_boundary_values_are_accepted(field):
    ChatCompletionRequest(model="m", messages=MESSAGES, **field)


@pytest.mark.parametrize(
    "content",
    ["text", [{"type": "text", "text": "hi"}], None],
    ids=["string", "parts", "null"],
)
def test_message_content_can_take_three_forms(content):
    assert ChatMessage(role="assistant", content=content).content == content


def test_stop_can_be_a_string_or_a_list():
    assert ChatCompletionRequest(model="m", messages=MESSAGES, stop="END").stop == "END"
    assert ChatCompletionRequest(model="m", messages=MESSAGES, stop=["a", "b"]).stop == ["a", "b"]


# ---------- response ----------


def test_usage_keeps_the_providers_extra_fields():
    usage = Usage.model_validate(
        {
            "queue_time": 0.316243081,
            "prompt_tokens": 79,
            "prompt_time": 0.005613352,
            "completion_tokens": 348,
            "completion_time": 0.36777389,
            "total_tokens": 427,
            "total_time": 0.373387242,
            "completion_tokens_details": {"reasoning_tokens": 49},
        }
    )
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (79, 348, 427)
    assert usage.model_extra["queue_time"] == 0.316243081
    assert usage.model_extra["completion_tokens_details"] == {"reasoning_tokens": 49}


def test_usage_fields_are_optional():
    usage = Usage()
    assert usage.total_tokens is None  # missing means "not reported", never a made-up zero


def test_a_realistic_response_parses():
    response = ChatCompletionResponse.model_validate(
        {
            "id": "chatcmpl-1",
            "created": 1796640122,
            "model": "groq/gpt-oss-20b",
            "system_fingerprint": "fp_feb9b278f1",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Hello!",
                        "reasoning": "thinking...",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }
    )
    assert response.object == "chat.completion"  # filled in by default
    assert response.choices[0].message.content == "Hello!"
    assert response.choices[0].message.model_extra["reasoning"] == "thinking..."
    assert response.model_extra["system_fingerprint"] == "fp_feb9b278f1"


def test_a_response_without_usage_or_finish_reason_is_fine():
    response = ChatCompletionResponse.model_validate(
        {
            "id": "x",
            "created": 1,
            "model": "m",
            "choices": [{"index": 0, "message": {"content": None}}],
        }
    )
    assert response.usage is None
    assert response.choices[0].finish_reason is None
    assert response.choices[0].message.content is None


def test_a_response_without_choices_is_rejected():
    with pytest.raises(ValidationError):
        ChatCompletionResponse.model_validate({"id": "x", "created": 1, "model": "m"})


# ---------- errors and model list ----------


def test_error_response_shape():
    body = ErrorResponse(error=ErrorBody(message="m", type="t")).model_dump()
    assert body == {"error": {"message": "m", "type": "t", "param": None, "code": None}}


def test_model_list_shape():
    listing = ModelList(data=[ModelObject(id="groq/a", owned_by="groq")]).model_dump()
    assert listing == {
        "object": "list",
        "data": [{"id": "groq/a", "object": "model", "created": 0, "owned_by": "groq"}],
    }
