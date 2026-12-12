import hashlib
import secrets
from typing import NamedTuple

KEY_PREFIX = "gw-"
DISPLAY_PREFIX_LENGTH = 8


class GeneratedKey(NamedTuple):
    full_key: str
    prefix: str
    key_hash: str


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def generate_key() -> GeneratedKey:
    full_key = KEY_PREFIX + secrets.token_urlsafe(32)
    return GeneratedKey(
        full_key=full_key,
        prefix=full_key[:DISPLAY_PREFIX_LENGTH],
        key_hash=hash_key(full_key),
    )
