"""
JWT verification compatible with Supabase Auth.

FastAPI never issues its own tokens in this architecture — Supabase Auth
handles signup/login/password storage entirely on the frontend via
supabase-js. This module only *verifies* the JWT Supabase already issued.

Two verification paths, selected by the token's own (untrusted, but
allow-listed) `alg` header — never by anything the caller asserts:

- HS256, the shared-secret path — `JWT_SECRET` (Settings > API > JWT
  Secret in the Supabase dashboard). This is what every project created
  before Supabase's JWT Signing Keys rollout uses, and what the test
  suite's locally-signed tokens always use (see tests/conftest.py).
- ES256/RS256, the asymmetric path — newer Supabase projects (JWT
  Signing Keys enabled) sign tokens with a private key and publish the
  matching PUBLIC key at `{SUPABASE_URL}/auth/v1/.well-known/jwks.json`.
  There is no shared secret to configure for these at all; verification
  fetches that public key (cached) instead.

Gating which key material is used strictly by an allow-listed `alg`
(never blindly trusting the header) avoids the classic algorithm-
confusion attack — an HS256 token can never be checked against the
JWKS-published public key, and an ES256/RS256 token can never be checked
against JWT_SECRET.
"""

import logging
import re
import ssl
from typing import Optional

import certifi
import jwt
from jwt import PyJWKClient, PyJWTError

from app.core.config import settings

logger = logging.getLogger("rally.security")

_ASYMMETRIC_ALGORITHMS = {"ES256", "RS256"}

EMAIL_MAX_LENGTH = 254
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_BYTES = 72

# Strict RFC 5322-aligned regex supporting plus-addressing (e.g. user+rally@domain.com)
# while rejecting consecutive dots and invalid domain labels.
_STRICT_EMAIL_REGEX = re.compile(
    r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)

_COMMON_WEAK_PASSWORDS = frozenset({
    "password",
    "password1",
    "password123",
    "password123!",
    "p@ssword1",
    "p@ssw0rd",
    "12345678",
    "123456789",
    "1234567890",
    "qwerty123",
    "qwerty123!",
    "admin123",
    "admin123!",
    "welcome1",
    "welcome1!",
    "letmein1!",
    "rally123!",
    "changeme1!",
})


class InvalidTokenError(Exception):
    pass


class TokenExpiredError(InvalidTokenError):
    """Raised specifically when a JWT's `exp` claim is in the past so callers
    can emit `WWW-Authenticate: Bearer error="token_expired"`."""
    pass


def sanitize_and_validate_email(raw_email: str) -> str:
    """Trims leading/trailing whitespace, normalizes to lowercase, and enforces
    strict RFC 5322 format + 254-character limit."""
    if not isinstance(raw_email, str):
        raise ValueError("Email must be a string.")
    email = raw_email.strip().lower()
    if not email:
        raise ValueError("Email is required.")
    if len(email) > EMAIL_MAX_LENGTH:
        raise ValueError(f"Email must be at most {EMAIL_MAX_LENGTH} characters.")
    if ".." in email:
        raise ValueError("Email cannot contain consecutive dots.")
    local_part = email.split("@", 1)[0]
    if len(local_part) > 64:
        raise ValueError("Email local part must be at most 64 characters.")
    if not _STRICT_EMAIL_REGEX.match(email):
        raise ValueError("Please enter a valid email address.")
    return email


def validate_password_policy(password: str, email: Optional[str] = None) -> str:
    """Validates password strength, UTF-8 byte bounds (<= 72 bytes to prevent
    bcrypt DoS/truncation), complexity, whitespace, and weak-pattern rules."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password is required.")
    if password != password.strip():
        raise ValueError("Password cannot start or end with spaces.")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"Password must be at least {PASSWORD_MIN_LENGTH} characters.")
    if len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise ValueError(f"Password must be at most {PASSWORD_MAX_BYTES} bytes.")
    if not any("A" <= ch <= "Z" for ch in password):
        raise ValueError("Password must contain at least 1 uppercase letter.")
    if not any("a" <= ch <= "z" for ch in password):
        raise ValueError("Password must contain at least 1 lowercase letter.")
    if not any("0" <= ch <= "9" for ch in password):
        raise ValueError("Password must contain at least 1 number.")
    # Allow arbitrary unicode/emojis/symbols; require at least 1 non-alphanumeric, non-space char
    if not re.search(r"[^A-Za-z0-9\s]", password):
        raise ValueError("Password must contain at least 1 special character.")
    if password.lower() in _COMMON_WEAK_PASSWORDS:
        raise ValueError("This password is too common. Please choose a stronger password.")
    if email:
        prefix = email.split("@", 1)[0].split("+", 1)[0].lower()
        if len(prefix) >= 3 and prefix in password.lower():
            raise ValueError("Password cannot contain your email username.")
    return password


_jwks_client: Optional[PyJWKClient] = None


def _get_jwks_client() -> Optional[PyJWKClient]:
    """Lazily built and cached for the life of the process — constructing
    a PyJWKClient doesn't itself hit the network; it fetches (and caches
    for its `lifespan`) the JWKS on first actual use. None when
    SUPABASE_URL isn't configured, since there's nowhere to fetch it from."""
    global _jwks_client
    if not settings.SUPABASE_URL:
        return None
    if _jwks_client is None:
        jwks_url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
        _jwks_client = PyJWKClient(jwks_url, cache_keys=True, timeout=5)
    return _jwks_client


def decode_supabase_jwt(token: str) -> dict:
    """Verifies signature, expiry, audience, and (when SUPABASE_URL is
    configured) issuer, then returns the decoded claims. Supports both
    asymmetric Supabase signing (ES256 / RS256 via JWKS) and legacy/local
    symmetric signing (HS256 with JWT_SECRET).

    Raises InvalidTokenError on any failure — callers should turn that into
    a 401, not leak the underlying jwt library exception to the client.
    """
    try:
        header = jwt.get_unverified_header(token)
    except Exception as exc:
        raise InvalidTokenError("Malformed token header.") from exc

    alg = header.get("alg", settings.JWT_ALGORITHM)

    decode_kwargs: dict = {}
    if settings.SUPABASE_URL:
        # Supabase issues tokens with iss=<project-url>/auth/v1. Only
        # enforced when SUPABASE_URL is set, so local/test setups that
        # don't have a real project configured aren't forced to fake one.
        decode_kwargs["issuer"] = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1"

    try:
        if alg == settings.JWT_ALGORITHM:
            if not settings.JWT_SECRET:
                raise InvalidTokenError("JWT_SECRET is not configured on the server.")
            payload = jwt.decode(
                token,
                settings.JWT_SECRET,
                algorithms=[settings.JWT_ALGORITHM],
                audience="authenticated",
                **decode_kwargs,
            )
        elif alg in _ASYMMETRIC_ALGORITHMS:
            jwks_client = _get_jwks_client()
            if jwks_client is None:
                raise InvalidTokenError(
                    "Received an asymmetrically-signed token but SUPABASE_URL is not configured to fetch its signing key."
                )
            signing_key = jwks_client.get_signing_key_from_jwt(token)
            payload = jwt.decode(
                token,
                signing_key.key,
                algorithms=[alg],
                audience="authenticated",
                **decode_kwargs,
            )
        else:
            raise InvalidTokenError(f"Unsupported token signing algorithm: {alg!r}.")
    except InvalidTokenError:
        raise
    except jwt.ExpiredSignatureError as exc:
        logger.info("JWT verification failed: ExpiredSignatureError")
        raise TokenExpiredError("Token has expired.") from exc
    except PyJWTError as exc:
        logger.info("JWT verification failed: %s", exc.__class__.__name__)
        raise InvalidTokenError("Invalid or expired token.") from exc
    except Exception as exc:
        logger.info("JWT verification failed: %s - %s", exc.__class__.__name__, str(exc))
        raise InvalidTokenError("Invalid or expired token.") from exc

    if not payload.get("sub"):
        raise InvalidTokenError("Token is missing a subject claim.")

    return payload


def get_user_id_from_token(token: str) -> str:
    """Returns the Supabase auth user id (the JWT `sub` claim)."""
    payload = decode_supabase_jwt(token)
    return payload["sub"]


def extract_profile_hints(claims: dict) -> tuple[Optional[str], Optional[str]]:
    """Pulls optional (full_name, avatar_url) hints out of Supabase's
    `user_metadata` claim, for use ONLY when first creating a profile.
    Metadata is user-supplied at signup and not guaranteed to exist or to
    use any particular key, so every lookup here is a soft fallback."""
    metadata = claims.get("user_metadata")
    if not isinstance(metadata, dict):
        return None, None

    full_name = metadata.get("full_name") or metadata.get("name")
    avatar_url = metadata.get("avatar_url") or metadata.get("picture")
    return full_name, avatar_url
