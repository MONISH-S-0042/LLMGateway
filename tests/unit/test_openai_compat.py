# tests/unit/test_openai_compat.py

import json

import httpx
import pytest

from app.errors import (
    InvalidRequestError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.providers.gemini import GeminiProvider
from app.providers.groq import GroqProvider
from app.schemas import ChatCompletionRequest

UPSTREAM = "openai/gpt-oss-20b"
COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1796640122,
    "model": UPSTREAM,
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 79, "completion_tokens": 348, "total_tokens": 427},
}


def chunk(text):
    return {
        "id": "c1",
        "object": "chat.completion.chunk",
        "model": UPSTREAM,
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
    }


CHUNK1, CHUNK2 = chunk("Hel"), chunk("lo")
USAGE_CHUNK = {
    "id": "c1",
    "object": "chat.completion.chunk",
    "model": UPSTREAM,
    "choices": [],
    "usage": {"prompt_tokens": 79, "completion_tokens": 348, "total_tokens": 427},
}


class Upstream:
    # a fake provider server: records every request and answers from a script
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome  # simulates a network failure
        return outcome

    @property
    def sent(self) -> dict:
        return json.loads(self.requests[-1].content)  # the JSON body of the last request


def json_response(status, body):
    return httpx.Response(status, json=body)


def sse_body(*chunks, done=True):
    text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
    return (text + ("data: [DONE]\n\n" if done else "")).encode()


def stream_response(*chunks):
    return httpx.Response(
        200, content=sse_body(*chunks), headers={"content-type": "text/event-stream"}
    )


def make_request(**extra):
    return ChatCompletionRequest(
        model="groq/gpt-oss-20b", messages=[{"role": "user", "content": "hi"}], **extra
    )


async def collect(stream):
    return [item async for item in stream]


@pytest.fixture
async def make_provider():
    clients = []

    def build(upstream, cls=GroqProvider, base_url="http://fake/v1/"):
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream), timeout=60)
        clients.append(client)
        return cls(client, "secret-key", base_url)

    yield build
    for client in clients:  # runs after the test: closes every client we created
        await client.aclose()


# ---------- normal calls ----------


async def test_successful_call(make_provider):
    upstream = Upstream(json_response(200, COMPLETION))
    provider = make_provider(upstream)
    result = await provider.chat_completion(
        make_request(temperature=0.2, reasoning_effort="low"), UPSTREAM
    )
    assert result.model == "groq/gpt-oss-20b"  # rewritten to the name the client asked for
    assert result.choices[0].message.content == "Hello!"
    assert result.usage.total_tokens == 427

    request = upstream.requests[-1]
    assert str(request.url) == "http://fake/v1/chat/completions"  # the trailing slash is stripped
    assert request.headers["authorization"] == "Bearer secret-key"
    assert upstream.sent == {
        "model": UPSTREAM,  # the provider's own name, not the gateway's
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.2,
        "reasoning_effort": "low",  # fields we don't know about pass through
        "stream": False,
    }


async def test_unset_fields_are_not_sent(make_provider):
    upstream = Upstream(json_response(200, COMPLETION))
    await make_provider(upstream).chat_completion(make_request(), UPSTREAM)
    assert "top_p" not in upstream.sent
    assert "max_tokens" not in upstream.sent


async def test_default_and_custom_timeouts(make_provider):
    seen = []

    def upstream(request):
        seen.append(request.extensions["timeout"]["read"])
        return json_response(200, COMPLETION)

    provider = make_provider(upstream)
    await provider.chat_completion(make_request(), UPSTREAM)
    await provider.chat_completion(make_request(), UPSTREAM, 120)
    assert seen == [60.0, 120.0]  # the client default, then the per-call override


# ---------- error mapping ----------


@pytest.mark.parametrize(
    ("status", "error_class", "client_status", "retryable"),
    [
        (429, ProviderRateLimitError, 429, False),
        (400, InvalidRequestError, 400, False),
        (422, InvalidRequestError, 400, False),
        (401, ProviderError, 502, False),
        (403, ProviderError, 502, False),
        (404, ProviderError, 502, False),
        (500, ProviderError, 502, True),
        (502, ProviderError, 502, True),
        (503, ProviderError, 502, True),
        (504, ProviderError, 502, True),
    ],
)
async def test_status_mapping(make_provider, status, error_class, client_status, retryable):
    upstream = Upstream(json_response(status, {"error": {"message": "from upstream"}}))
    with pytest.raises(error_class) as info:
        await make_provider(upstream).chat_completion(make_request(), UPSTREAM)
    assert info.value.status_code == client_status
    assert info.value.retryable is retryable


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, "from upstream"),  # a bad request: the provider's explanation is useful
        (429, "Groq rate limit: from upstream"),
        (503, "Groq error 503"),  # server errors: the details stay in our logs
        (401, "Groq error 401"),  # never tell a client about our own key problems
    ],
)
async def test_what_clients_are_told(make_provider, status, expected):
    upstream = Upstream(json_response(status, {"error": {"message": "from upstream"}}))
    with pytest.raises(Exception) as info:
        await make_provider(upstream).chat_completion(make_request(), UPSTREAM)
    assert info.value.message == expected


async def test_an_error_body_that_is_not_json_still_gives_a_message(make_provider):
    upstream = Upstream(httpx.Response(429, text="Too many requests, slow down"))
    with pytest.raises(ProviderRateLimitError, match="slow down"):
        await make_provider(upstream).chat_completion(make_request(), UPSTREAM)


async def test_geminis_list_shaped_error_body_still_gives_a_message(make_provider):
    upstream = Upstream(json_response(400, [{"error": {"message": "model retired"}}]))
    with pytest.raises(InvalidRequestError, match="model retired"):
        await make_provider(upstream).chat_completion(make_request(), UPSTREAM)


async def test_timeout_becomes_a_504_and_is_not_retryable(make_provider):
    upstream = Upstream(httpx.ReadTimeout("slow"))
    with pytest.raises(ProviderTimeoutError) as info:
        await make_provider(upstream).chat_completion(make_request(), UPSTREAM)
    assert info.value.status_code == 504
    assert info.value.message == "Groq did not respond in time"
    assert info.value.retryable is False


async def test_connection_failure_is_a_retryable_502(make_provider):
    upstream = Upstream(httpx.ConnectError("refused"))
    with pytest.raises(ProviderError) as info:
        await make_provider(upstream).chat_completion(make_request(), UPSTREAM)
    assert info.value.message == "Could not reach Groq"
    assert info.value.retryable is True


async def test_a_200_with_a_broken_body_is_an_error(make_provider):
    upstream = Upstream(httpx.Response(200, text="this is not json"))
    with pytest.raises(ProviderError, match="invalid response"):
        await make_provider(upstream).chat_completion(make_request(), UPSTREAM)


@pytest.mark.parametrize(
    ("cls", "name", "label"),
    [(GroqProvider, "groq", "Groq"), (GeminiProvider, "gemini", "Gemini")],
)
async def test_each_provider_names_itself(make_provider, cls, name, label):
    provider = make_provider(Upstream(json_response(503, {})), cls=cls)
    assert provider.name == name
    with pytest.raises(ProviderError, match=f"{label} error 503"):
        await provider.chat_completion(make_request(), UPSTREAM)


# ---------- streaming ----------


async def test_stream_yields_chunks_with_the_gateway_model_name(make_provider):
    upstream = Upstream(stream_response(CHUNK1, CHUNK2, USAGE_CHUNK))
    stream = make_provider(upstream).chat_completion_stream(make_request(stream=True), UPSTREAM)
    chunks = await collect(stream)
    assert len(chunks) == 3  # the [DONE] line is not passed on
    assert {c["model"] for c in chunks} == {"groq/gpt-oss-20b"}
    assert chunks[0]["choices"][0]["delta"]["content"] == "Hel"
    assert chunks[-1]["usage"]["total_tokens"] == 427
    assert upstream.sent["stream"] is True
    assert upstream.sent["model"] == UPSTREAM


async def test_stream_asks_for_usage_unless_the_client_chose_otherwise(make_provider):
    upstream = Upstream(stream_response(CHUNK1))
    await collect(
        make_provider(upstream).chat_completion_stream(make_request(stream=True), UPSTREAM)
    )
    assert upstream.sent["stream_options"] == {"include_usage": True}

    upstream = Upstream(stream_response(CHUNK1))
    request = make_request(stream=True, stream_options={"include_usage": False})
    await collect(make_provider(upstream).chat_completion_stream(request, UPSTREAM))
    assert upstream.sent["stream_options"] == {"include_usage": False}  # the client's choice wins


async def test_a_provider_can_switch_the_usage_request_off(make_provider):
    class NoUsage(GroqProvider):
        send_stream_usage = False

    upstream = Upstream(stream_response(CHUNK1))
    provider = make_provider(upstream, cls=NoUsage)
    await collect(provider.chat_completion_stream(make_request(stream=True), UPSTREAM))
    assert "stream_options" not in upstream.sent


async def test_comments_and_blank_lines_are_ignored(make_provider):
    body = b": keep-alive\n\n\n" + sse_body(CHUNK1)
    upstream = Upstream(httpx.Response(200, content=body))
    stream = make_provider(upstream).chat_completion_stream(make_request(stream=True), UPSTREAM)
    assert len(await collect(stream)) == 1


async def test_nothing_after_done_is_read(make_provider):
    body = sse_body(CHUNK1) + sse_body(CHUNK2, done=False)  # a chunk after [DONE]
    upstream = Upstream(httpx.Response(200, content=body))
    stream = make_provider(upstream).chat_completion_stream(make_request(stream=True), UPSTREAM)
    assert len(await collect(stream)) == 1


async def test_the_stream_is_lazy(make_provider):
    upstream = Upstream(stream_response(CHUNK1))
    stream = make_provider(upstream).chat_completion_stream(make_request(stream=True), UPSTREAM)
    assert upstream.requests == []  # creating the generator sent nothing
    await anext(stream)
    assert len(upstream.requests) == 1  # the first request happens on the first chunk
    await stream.aclose()  # closing early must be clean


@pytest.mark.parametrize(
    ("status", "error_class", "retryable"),
    [
        (429, ProviderRateLimitError, False),
        (503, ProviderError, True),
        (400, InvalidRequestError, False),
    ],
)
async def test_errors_before_the_first_chunk_are_raised_on_the_first_pull(
    make_provider, status, error_class, retryable
):
    upstream = Upstream(json_response(status, {"error": {"message": "nope"}}))
    stream = make_provider(upstream).chat_completion_stream(make_request(stream=True), UPSTREAM)
    with pytest.raises(error_class) as info:
        await anext(stream)
    assert info.value.retryable is retryable


async def test_a_broken_chunk_is_an_error(make_provider):
    upstream = Upstream(httpx.Response(200, content=b"data: {not json\n\n"))
    stream = make_provider(upstream).chat_completion_stream(make_request(stream=True), UPSTREAM)
    with pytest.raises(ProviderError, match="invalid stream chunk"):
        await anext(stream)


async def test_stream_timeout_and_connection_errors(make_provider):
    stream = make_provider(Upstream(httpx.ReadTimeout("slow"))).chat_completion_stream(
        make_request(stream=True), UPSTREAM
    )
    with pytest.raises(ProviderTimeoutError):
        await anext(stream)

    stream = make_provider(Upstream(httpx.ConnectError("refused"))).chat_completion_stream(
        make_request(stream=True), UPSTREAM
    )
    with pytest.raises(ProviderError) as info:
        await anext(stream)
    assert info.value.retryable is True
