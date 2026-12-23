"""Phase 5 / X-09: shape-based redaction (core/log.py).

The literal-secret path (``register_secret``) is Phase 0 behaviour and must stay byte-identical;
these tests cover the *shape* masks that catch a key nobody registered.
"""
import pytest

from core.log import redact, register_secret


@pytest.mark.parametrize("raw, secret", [
    ("Authorization: Bearer CP_abc123def", "CP_abc123def"),
    ("Authorization: Bearer abcdef123456", "abcdef123456"),
    ("token CP_J9CYbME41H9tiCrTtxUfXhAHEytzA8 leaked", "CP_J9CYbME41H9tiCrTtxUfXhAHEytzA8"),
    ("GET https://x/account?apikey=ABCDEF123456", "ABCDEF123456"),
    ("config api_key=ABCDEF123456", "ABCDEF123456"),
    ('{"api_key": "supersecretvalue"}', "supersecretvalue"),
])
def test_shape_masks_hide_the_value(raw, secret):
    masked = redact(raw)
    assert secret not in masked
    assert "<redacted>" in masked


def test_bearer_shape_keeps_its_marker():
    assert redact("Authorization: Bearer CP_abc123def") == "Authorization: Bearer <redacted>"


def test_json_api_key_shape_keeps_its_key_name():
    assert redact('{"api_key": "supersecretvalue"}') == '{"api_key": "<redacted>"}'


@pytest.mark.parametrize("text", [
    "the API key is stored in config",
    "apikey= not set",
    "api_key=?",
    "plain text with no secrets",
])
def test_shape_masks_do_not_touch_prose(text):
    assert redact(text) == text


def test_literal_registered_secret_still_redacted():
    register_secret("literal-secret-value-123")
    assert redact("x literal-secret-value-123 y") == "x <redacted> y"
