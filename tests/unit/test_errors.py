# tests/unit/test_errors.py

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.errors import (
    AllModelsUnavailableError,
    AuthenticationError,
    BudgetExceededError,
    ConflictError,
    GatewayError,
    InvalidRequestError,
    LimitsUnavailableError,
    ModelNotFoundError,
    NotFoundError,
    PermissionDeniedError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    RateLimitError,
    register_error_handlers,
)
from app.schemas import ChatCompletionRequest


@pytest.mark.parametrize(
    ("error_class", "status"),
    [
        (InvalidRequestError, 400),
        (AuthenticationError, 401),
        (PermissionDeniedError, 403),
        (NotFoundError, 404),
        (ModelNotFoundError, 404),
        (ConflictError, 409),
        (RateLimitError, 429),
        (BudgetExceededError, 429),
        (ProviderRateLimitError, 429),
        (ProviderError, 502),
        (LimitsUnavailableError, 503),
        (AllModelsUnavailableError, 503),
        (ProviderTimeoutError, 504),
    ],
)
def test_each_error_has_its_http_status(error_class, status):
    assert error_class("x").status_code == status


def test_base_error_defaults():
    error = GatewayError("boom")
    assert error.message == "boom"
    assert error.status_code == 500
    assert error.param is None
    assert error.headers == {}  # no headers unless given
    assert error.retryable is False  # nothing is retried unless marked


def test_code_override_affects_only_that_error():
    assert ProviderError("a", code="groq_503").code == "groq_503"
    assert ProviderError("b").code == "provider_error"  # the class default is untouched


def test_retryable_flag():
    assert ProviderError("a").retryable is False
    assert ProviderError("b", retryable=True).retryable is True
    assert ProviderTimeoutError("c").retryable is False  # timeouts are never retried


def test_headers_are_kept():
    assert RateLimitError("slow", headers={"Retry-After": "5"}).headers == {"Retry-After": "5"}


def make_client() -> TestClient:
    # a tiny app that raises on purpose, with the real error handlers attached
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/rate")
    async def rate():
        raise RateLimitError("slow down", param="x", headers={"Retry-After": "7"})

    @app.get("/crash")
    async def crash():
        raise RuntimeError("secret detail")

    @app.post("/echo")
    async def echo(body: ChatCompletionRequest):
        return {"ok": True}

    # do not re-raise server errors in the test, so we can inspect the 500 response
    return TestClient(app, raise_server_exceptions=False)


def test_gateway_error_becomes_openai_shaped_json():
    response = make_client().get("/rate")
    assert response.status_code == 429
    assert response.headers["retry-after"] == "7"  # headers on the error reach the response
    assert response.json() == {
        "error": {
            "message": "slow down",
            "type": "rate_limit_error",
            "param": "x",
            "code": "rate_limit_exceeded",
        }
    }


def test_unexpected_error_hides_its_details():
    response = make_client().get("/crash")
    assert response.status_code == 500
    assert response.json()["error"]["message"] == "Internal server error"
    assert "secret detail" not in response.text  # internal details never reach the client


@pytest.mark.parametrize(
    ("payload", "param"),
    [
        ({"model": "m", "messages": []}, "messages"),
        (
            {"model": "m", "messages": [{"role": "user", "content": "hi"}], "temperature": 5},
            "temperature",
        ),
        ({"model": "m", "messages": [{"role": "banana", "content": "hi"}]}, "messages.0.role"),
    ],
)
def test_validation_errors_become_400_with_the_field_name(payload, param):
    response = make_client().post("/echo", json=payload)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["param"] == param
