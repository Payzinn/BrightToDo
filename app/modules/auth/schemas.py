import uuid
from datetime import datetime
from typing import Self

from email_validator import EmailNotValidError, validate_email
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.modules.users.models import normalize_email

MIN_PASSWORD_LENGTH = 15
MAX_PASSWORD_LENGTH = 128
MAX_EMAIL_LENGTH = 320


class RegistrationData(BaseModel):
    email: str
    password: str
    password_confirmation: str

    @field_validator("email", mode="before")
    @classmethod
    def validate_email_address(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("Введите корректный адрес электронной почты")
        normalized = normalize_email(value)
        if len(normalized) > MAX_EMAIL_LENGTH:
            raise ValueError("Адрес электронной почты слишком длинный")
        try:
            validate_email(normalized, check_deliverability=False)
        except EmailNotValidError as exc:
            raise ValueError("Введите корректный адрес электронной почты") from exc
        return normalized

    @field_validator("password", mode="before")
    @classmethod
    def validate_password(cls, value: object) -> str:
        if not isinstance(value, str):
            value = ""
        if len(value) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"Пароль должен содержать не менее {MIN_PASSWORD_LENGTH} символов")
        if len(value) > MAX_PASSWORD_LENGTH:
            raise ValueError(f"Пароль должен содержать не более {MAX_PASSWORD_LENGTH} символов")
        return value

    @field_validator("password_confirmation", mode="before")
    @classmethod
    def coerce_password_confirmation(cls, value: object) -> str:
        return value if isinstance(value, str) else ""

    @model_validator(mode="after")
    def passwords_match(self) -> Self:
        if self.password != self.password_confirmation:
            raise ValueError("Пароли не совпадают")
        return self


class LoginData(BaseModel):
    email: str
    password: str

    @field_validator("email", "password", mode="before")
    @classmethod
    def coerce_string(cls, value: object) -> str:
        return value if isinstance(value, str) else ""

    @field_validator("email")
    @classmethod
    def normalize_login_email(cls, value: str) -> str:
        return normalize_email(value)


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    created_at: datetime
