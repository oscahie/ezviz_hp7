"""login/v6: RSA-wrapped password digest, as the EZVIZ app 7.6+ sends it (#90)."""
from __future__ import annotations

import base64
from unittest.mock import MagicMock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from custom_components.ezviz_hp7 import channel99
from custom_components.ezviz_hp7.pylocalapi.client import EzvizClient
from custom_components.ezviz_hp7.pylocalapi.exceptions import PyEzvizError

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLIC = base64.b64encode(
    _PRIVATE.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
).decode()


def _unwrap(value: str) -> str:
    return _PRIVATE.decrypt(base64.b64decode(value), padding.PKCS1v15()).decode()


def test_password_digest_is_wrapped_with_the_epoch():
    wrapped = EzvizClient._encrypt_login_password(_PUBLIC, "d" * 32, now=1700000000)
    assert _unwrap(wrapped) == f"{'d' * 32},1700000000"


def test_v6_is_preferred_when_the_key_is_served():
    client = EzvizClient("user@example.invalid", "secret", "eu")
    client._fetch_login_public_key = lambda: _PUBLIC
    endpoint, password = client._login_credentials()
    assert endpoint == "/v3/users/login/v6"
    assert _unwrap(password).startswith(client.password + ",")


def test_v5_fallback_without_key():
    client = EzvizClient("user@example.invalid", "secret", "eu")

    def _no_key():
        raise PyEzvizError("Login public key unavailable")

    client._fetch_login_public_key = _no_key
    assert client._login_credentials() == ("/v3/users/login/v5", client.password)


def test_channel99_logs_in_with_v6():
    push = channel99.Channel99Push(
        "user@example.invalid", "api.example.invalid", None, {}, lambda s: None,
        lambda m: None,
    )
    push._request = MagicMock(return_value={"publicKey": _PUBLIC})
    endpoint, password = push._login_password("secret")
    assert endpoint == "/v3/users/login/v6"
    assert _unwrap(password).split(",")[0] == channel99.hashlib.md5(b"secret").hexdigest()
