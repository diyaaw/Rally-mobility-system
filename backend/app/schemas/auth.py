from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.security import (
    PASSWORD_MAX_BYTES,
    sanitize_and_validate_email,
    validate_password_policy,
)


class AuthenticatedUser(BaseModel):
    """Returned by get_current_user(). Carries a couple of extra optional
    hints (sourced from Supabase user_metadata, for first-time profile
    creation only) beyond the minimal {id, email} shape — those hints are
    never included in an API response, only `id` and `email` are."""

    id: str
    email: Optional[str] = None
    full_name_hint: Optional[str] = None
    avatar_url_hint: Optional[str] = None


class ProfileOut(BaseModel):
    model_config = {"from_attributes": True}

    full_name: Optional[str] = None
    avatar_url: Optional[str] = None


class ProfileUpdate(BaseModel):
    full_name: Optional[str] = Field(default=None, max_length=100)
    avatar_url: Optional[str] = Field(default=None, max_length=2048)

    @field_validator("full_name")
    @classmethod
    def sanitize_full_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned if cleaned else None


class MeResponse(BaseModel):
    id: str
    email: Optional[str] = None
    profile: Optional[ProfileOut] = None


class LoginRequest(BaseModel):
    """Pydantic v2 login payload schema with email sanitization and bcrypt-safe
    password bounds."""

    email: str
    password: str = Field(..., min_length=1)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return sanitize_and_validate_email(v)

    @field_validator("password")
    @classmethod
    def validate_login_password(cls, v: str) -> str:
        if v != v.strip():
            raise ValueError("Password cannot start or end with spaces.")
        if len(v.encode("utf-8")) > PASSWORD_MAX_BYTES:
            raise ValueError(f"Password must be at most {PASSWORD_MAX_BYTES} bytes.")
        return v


class RegisterRequest(BaseModel):
    """Pydantic v2 registration schema enforcing email normalization, strict
    password policy, email-prefix exclusion, and confirmation matching."""

    first_name: str = Field(..., min_length=1, max_length=50)
    last_name: str = Field(..., min_length=1, max_length=50)
    email: str
    password: str
    confirm_password: str

    @field_validator("first_name", "last_name")
    @classmethod
    def strip_names(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Name cannot be blank.")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return sanitize_and_validate_email(v)

    @model_validator(mode="after")
    def validate_passwords(self) -> "RegisterRequest":
        validate_password_policy(self.password, email=self.email)
        if self.password != self.confirm_password:
            raise ValueError("Passwords do not match.")
        return self


class PasswordResetRequest(BaseModel):
    """Pydantic v2 password reset schema enforcing policy and confirmation match."""

    password: str
    confirm_password: str

    @model_validator(mode="after")
    def validate_passwords(self) -> "PasswordResetRequest":
        validate_password_policy(self.password)
        if self.password != self.confirm_password:
            raise ValueError("Passwords do not match.")
        return self
