from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.schemas import ErrorBody, ErrorResponse


class GatewayError(Exception):
    status_code = 500
    error_type = "api_error"
    code: str | None = None
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        param: str | None = None,
        code: str | None = None,
        headers: dict[str, str] | None = None,
        retryable: bool | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.param = param
        self.headers = headers or {}
        if code is not None:
            self.code = code
        if retryable is not None:
            self.retryable = retryable


class InvalidRequestError(GatewayError):
    status_code = 400
    error_type = "invalid_request_error"


class AuthenticationError(GatewayError):
    status_code = 401
    error_type = "authentication_error"
    code = "invalid_api_key"


class PermissionDeniedError(GatewayError):
    status_code = 403
    error_type = "permission_error"
    code = "permission_denied"


class NotFoundError(GatewayError):
    status_code = 404
    error_type = "invalid_request_error"
    code = "not_found"


class ConflictError(GatewayError):
    status_code = 409
    error_type = "invalid_request_error"
    code = "conflict"


class ModelNotFoundError(GatewayError):
    status_code = 404
    error_type = "invalid_request_error"
    code = "model_not_found"


class RateLimitError(GatewayError):
    status_code = 429
    error_type = "rate_limit_error"
    code = "rate_limit_exceeded"


class BudgetExceededError(GatewayError):
    status_code = 429
    error_type = "insufficient_quota"
    code = "budget_exceeded"


class LimitsUnavailableError(GatewayError):
    status_code = 503
    error_type = "api_error"
    code = "limits_unavailable"


class ProviderRateLimitError(GatewayError):
    status_code = 429
    error_type = "rate_limit_error"
    code = "provider_rate_limited"


class ProviderError(GatewayError):
    status_code = 502
    error_type = "api_error"
    code = "provider_error"


class ProviderTimeoutError(GatewayError):
    status_code = 504
    error_type = "api_error"
    code = "provider_timeout"


class AllModelsUnavailableError(GatewayError):
    status_code = 503
    error_type = "api_error"
    code = "models_unavailable"


def _error_response(
    status_code: int,
    message: str,
    error_type: str,
    param: str | None = None,
    code: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = ErrorResponse(
        error=ErrorBody(message=message, type=error_type, param=param, code=code)
    )
    return JSONResponse(
        status_code=status_code, content=body.model_dump(), headers=headers
    )


async def gateway_error_handler(request: Request, exc: GatewayError) -> JSONResponse:
    return _error_response(
        exc.status_code, exc.message, exc.error_type, exc.param, exc.code, exc.headers
    )


async def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    first = exc.errors()[0]
    location = ".".join(str(part) for part in first["loc"] if part != "body")
    message = f"{location}: {first['msg']}" if location else first["msg"]
    return _error_response(
        400, message, "invalid_request_error", param=location or None
    )


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    return _error_response(
        500, "Internal server error", "api_error", code="internal_error"
    )


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(GatewayError, gateway_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
