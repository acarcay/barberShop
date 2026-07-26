"""Password hashing, token round-trips and the opaque-secret helpers."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import jwt
import pytest

from app.core.config import Settings
from app.core.exceptions import UnauthorizedError
from app.core.principal import Principal
from app.core.security import (
    create_access_token,
    create_access_token_for,
    decode_access_token,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    tokens_match,
    verify_password,
)


# --- passwords --------------------------------------------------------------
def test_password_hash_round_trip() -> None:
    hashed = hash_password("correct horse battery staple")

    assert hashed != "correct horse battery staple"
    assert verify_password("correct horse battery staple", hashed)
    assert not verify_password("wrong password", hashed)


def test_hashes_are_salted() -> None:
    assert hash_password("same") != hash_password("same")


def test_argon2id_is_the_algorithm() -> None:
    """Pinned because it is a security property, not an implementation detail."""
    assert hash_password("anything").startswith("$argon2id$")


def test_a_missing_hash_never_verifies() -> None:
    """A user with no password must not be satisfiable by any input, including ''."""
    assert not verify_password("", None)
    assert not verify_password("anything at all", None)


# --- access tokens ----------------------------------------------------------
def test_access_token_round_trip(settings: Settings) -> None:
    token = create_access_token("user-1", settings=settings)

    payload = decode_access_token(token, settings=settings)

    assert payload.subject == "user-1"
    assert payload.expires_at > payload.issued_at
    assert payload.is_platform_admin is False


def test_a_principal_round_trips_through_a_token(settings: Settings) -> None:
    user_id = uuid4()
    principal = Principal(user_id=user_id, token_id="jti-1", is_platform_admin=True)  # noqa: S106

    restored = decode_access_token(
        create_access_token_for(principal, settings=settings), settings=settings
    ).to_principal()

    assert restored == principal


def test_the_token_carries_no_business_or_role(settings: Settings) -> None:
    """The claim set is the contract: authority is resolved per request, not signed.

    A ``tid`` or ``role`` claim reappearing here would mean somebody reintroduced
    business-scoped sessions without updating the authorisation layer.
    """
    token = create_access_token(str(uuid4()), settings=settings)

    claims = jwt.decode(token, settings.SECRET_KEY.get_secret_value(), algorithms=["HS256"])

    assert set(claims) == {"sub", "iat", "exp", "jti", "typ"}


def test_a_non_uuid_subject_is_not_an_identity(settings: Settings) -> None:
    """A valid signature over the wrong shape is still not a principal."""
    token = create_access_token("not-a-uuid", settings=settings)

    with pytest.raises(UnauthorizedError, match="subject"):
        decode_access_token(token, settings=settings).to_principal()


def test_expired_token_is_rejected(settings: Settings) -> None:
    token = create_access_token("user-1", settings=settings, expires_in=timedelta(seconds=-1))

    with pytest.raises(UnauthorizedError, match="expired"):
        decode_access_token(token, settings=settings)


def test_tampered_token_is_rejected(settings: Settings) -> None:
    token = create_access_token("user-1", settings=settings)

    with pytest.raises(UnauthorizedError, match="invalid"):
        decode_access_token(token + "x", settings=settings)


def test_a_token_of_the_wrong_type_is_rejected(settings: Settings) -> None:
    """Guards against some future refresh or reset JWT being accepted as an
    access token just because it is correctly signed."""
    token = jwt.encode(
        {"sub": "user-1", "iat": 1000000000, "exp": 4102444800, "typ": "something-else"},
        settings.SECRET_KEY.get_secret_value(),
        algorithm="HS256",
    )

    with pytest.raises(UnauthorizedError, match="token type"):
        decode_access_token(token, settings=settings)


# --- opaque secrets ---------------------------------------------------------
def test_opaque_tokens_are_unique_and_url_safe() -> None:
    tokens = {generate_opaque_token() for _ in range(100)}

    assert len(tokens) == 100
    assert all(token.replace("-", "").replace("_", "").isalnum() for token in tokens)
    # 32 bytes of entropy, base64url-encoded.
    assert all(len(token) >= 43 for token in tokens)


def test_hashing_an_opaque_token_is_deterministic_and_one_way() -> None:
    token = generate_opaque_token()

    digest = hash_opaque_token(token)

    assert digest == hash_opaque_token(token)
    assert token not in digest
    assert len(digest) == 64


def test_token_comparison_matches_only_equal_digests() -> None:
    first, second = generate_opaque_token(), generate_opaque_token()

    assert tokens_match(hash_opaque_token(first), hash_opaque_token(first))
    assert not tokens_match(hash_opaque_token(first), hash_opaque_token(second))
