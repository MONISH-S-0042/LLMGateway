import secrets
from typing import Annotated

from fastapi import Header

from app.config import get_settings
from app.errors import AuthenticationError


async def require_admin(authorization: Annotated[str | None, Header()] = None) -> None:
    expected = get_settings().admin_api_key
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(
        token.encode(), expected.encode()
    ):
        raise AuthenticationError("Invalid or missing admin key")
