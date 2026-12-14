# tests/unit/test_security.py

from app.security import KEY_PREFIX, generate_key, hash_key


def test_generated_key_has_the_expected_shape():
    key = generate_key()
    assert key.full_key.startswith(KEY_PREFIX)  # starts with "gw-"
    assert len(key.full_key) == 46  # 3 prefix characters + 43 random ones
    assert key.prefix == key.full_key[:8]  # the display prefix is the first 8 characters
    assert len(key.key_hash) == 64  # SHA-256 written as hex


def test_stored_hash_matches_the_key():
    key = generate_key()
    assert hash_key(key.full_key) == key.key_hash  # the lookup value is reproducible


def test_keys_are_unique():
    keys = {generate_key().full_key for _ in range(200)}  # a set drops duplicates
    assert len(keys) == 200


def test_hash_is_deterministic_and_matches_the_known_value():
    expected = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    assert hash_key("hello") == expected  # the well-known SHA-256 of "hello"
    assert hash_key("hello") == hash_key("hello")  # same input, same output


def test_one_character_changes_the_whole_hash():
    assert hash_key("hello") != hash_key("hello!")
