import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.security import (
    TokenExpiredError,
    decode_supabase_jwt,
    sanitize_and_validate_email,
    validate_password_policy,
)
from app.dependencies.trip import verify_trip_leader
from app.main import app
from app.models.enums import MemberRole, MemberStatus
from app.schemas.auth import LoginRequest, PasswordResetRequest, RegisterRequest
from tests.conftest import DEFAULT_TEST_USER_ID, make_token

client = TestClient(app)


# ---- 1. Email Edge Cases ----

def test_email_sanitization_and_plus_addressing():
    assert sanitize_and_validate_email("  User+Rally@Domain.COM ") == "user+rally@domain.com"
    assert sanitize_and_validate_email("first.last+tag@sub.example.co.uk") == "first.last+tag@sub.example.co.uk"


@pytest.mark.parametrize(
    "bad_email",
    [
        "",
        "   ",
        "not-an-email",
        "user..name@domain.com",
        ".user@domain.com",
        "user.@domain.com",
        "user@domain",
        "user@-domain.com",
        f"{'a' * 243}@domain.com",  # 254+ chars total
        f"{'a' * 65}@domain.com",   # local part > 64 chars
    ],
)
def test_invalid_emails_rejected(bad_email):
    with pytest.raises(ValueError):
        sanitize_and_validate_email(bad_email)


# ---- 2. Password Policy Edge Cases ----

def test_valid_utf8_and_emoji_password_accepted():
    pw = "R@llySafe2026🚗!"
    assert validate_password_policy(pw, email="driver@rally.app") == pw


def test_password_bcrypt_72_byte_bound_enforced():
    # 72 ASCII bytes -> valid
    valid_72 = "Aa1!" + ("x" * 68)
    assert len(valid_72.encode("utf-8")) == 72
    assert validate_password_policy(valid_72) == valid_72

    # 73 ASCII bytes -> rejected
    too_long_73 = valid_72 + "x"
    with pytest.raises(ValueError, match="72 bytes"):
        validate_password_policy(too_long_73)

    # Multi-byte emojis exceeding 72 UTF-8 bytes even if character count < 72
    emoji_over_72 = "Aa1!" + ("🚗" * 18)  # 4 + 72 = 76 bytes
    assert len(emoji_over_72) == 22
    with pytest.raises(ValueError, match="72 bytes"):
        validate_password_policy(emoji_over_72)


@pytest.mark.parametrize(
    "weak_pw",
    [
        "Short1!",               # < 8 chars
        "alllowercase1!",        # no uppercase
        "ALLUPPERCASE1!",        # no lowercase
        "NoNumbersHere!",        # no digit
        "NoSpecial1234",         # no special char
        " LeadingSpace1!",       # leading whitespace
        "TrailingSpace1! ",      # trailing whitespace
        "Password123!",          # common breached pattern
        "12345678",              # common numeric
    ],
)
def test_weak_or_malformed_passwords_rejected(weak_pw):
    with pytest.raises(ValueError):
        validate_password_policy(weak_pw)


def test_password_rejects_email_prefix():
    with pytest.raises(ValueError, match="email username"):
        validate_password_policy("MyAlicePass1!", email="alice+rally@example.com")


def test_register_and_reset_require_matching_confirmation():
    with pytest.raises(ValidationError):
        RegisterRequest(
            first_name="Alex",
            last_name="Rivera",
            email="alex@rally.app",
            password="StrongPass1!",
            confirm_password="DifferentPass1!",
        )

    with pytest.raises(ValidationError):
        PasswordResetRequest(
            password="StrongPass1!",
            confirm_password="DifferentPass1!",
        )

    req = RegisterRequest(
        first_name=" Alex ",
        last_name=" Rivera ",
        email=" Alex+Test@Rally.App ",
        password="StrongPass1!",
        confirm_password="StrongPass1!",
    )
    assert req.email == "alex+test@rally.app"
    assert req.first_name == "Alex"
    assert req.last_name == "Rivera"


def test_login_request_sanitizes_email_and_rejects_edge_whitespace_password():
    req = LoginRequest(email="  User+1@Rally.App ", password="AnyPassword1!")
    assert req.email == "user+1@rally.app"

    with pytest.raises(ValidationError):
        LoginRequest(email="user@rally.app", password=" Pass123! ")


# ---- 3. Token Expiry & WWW-Authenticate Header ----

def test_expired_token_raises_token_expired_error_and_www_authenticate_header():
    expired_token = make_token(expires_in_seconds=-30)
    with pytest.raises(TokenExpiredError):
        decode_supabase_jwt(expired_token)

    resp = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {expired_token}"})
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == 'Bearer error="token_expired"'


def test_invalid_token_returns_www_authenticate_invalid_token_header():
    resp = client.get("/api/v1/auth/me", headers={"Authorization": "Bearer invalid.jwt.token"})
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == 'Bearer error="invalid_token"'


# ---- 4. RBAC Trip Leader Guard ----

def test_verify_trip_leader_blocks_regular_member_with_403():
    trip = SimpleNamespace(id=uuid.uuid4(), started_by=uuid.uuid4())
    member = SimpleNamespace(
        user_id=uuid.UUID(DEFAULT_TEST_USER_ID),
        role=MemberRole.MEMBER,
        status=MemberStatus.ACTIVE,
    )
    with pytest.raises(HTTPException) as exc_info:
        verify_trip_leader((trip, member))
    assert exc_info.value.status_code == 403


def test_verify_trip_leader_allows_group_leader():
    trip = SimpleNamespace(id=uuid.uuid4(), started_by=uuid.uuid4())
    leader = SimpleNamespace(
        user_id=uuid.UUID(DEFAULT_TEST_USER_ID),
        role=MemberRole.LEADER,
        status=MemberStatus.ACTIVE,
    )
    assert verify_trip_leader((trip, leader)) is trip

