import uuid
from typing import Self

from pydantic import BaseModel, field_validator, model_validator

from app.modules.companies.exceptions import UnknownPermissionError
from app.modules.companies.permissions import validate_permissions

MAX_COMPANY_NAME_LENGTH = 100
MIN_COMPANY_NAME_LENGTH = 2
MAX_COMPANY_DESCRIPTION_LENGTH = 500
MAX_ROLE_NAME_LENGTH = 50


def _normalize_company_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Укажите название компании")
    normalized = value.strip()
    if len(normalized) < MIN_COMPANY_NAME_LENGTH:
        raise ValueError("Название компании должно содержать не менее 2 символов")
    if len(normalized) > MAX_COMPANY_NAME_LENGTH:
        raise ValueError("Название компании должно содержать не более 100 символов")
    return normalized


def _normalize_role_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Укажите название роли")
    normalized = value.strip()
    if not normalized:
        raise ValueError("Название роли не может быть пустым")
    if len(normalized) > MAX_ROLE_NAME_LENGTH:
        raise ValueError("Название роли должно содержать не более 50 символов")
    return normalized


def _parse_uuid(value: object, message: str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        raise ValueError(message)
    try:
        return uuid.UUID(value.strip())
    except ValueError as exc:
        raise ValueError(message) from exc


class UserCompanyResponse(BaseModel):
    id: uuid.UUID
    name: str
    role_name: str
    is_owner: bool


class CompanyData(BaseModel):
    name: str
    description: str | None = None

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str:
        return _normalize_company_name(value)

    @field_validator("description", mode="before")
    @classmethod
    def validate_description(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("Некорректное описание компании")
        normalized = value.strip()
        if not normalized:
            return None
        if len(normalized) > MAX_COMPANY_DESCRIPTION_LENGTH:
            raise ValueError("Описание компании должно содержать не более 500 символов")
        return normalized


class RoleCreateData(BaseModel):
    name: str
    permissions: list[str] = []

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str:
        return _normalize_role_name(value)

    @field_validator("permissions", mode="before")
    @classmethod
    def validate_permission_list(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("Некорректный список разрешений")
        try:
            return sorted(validate_permissions(value))
        except UnknownPermissionError as exc:
            raise ValueError("Указано неизвестное разрешение") from exc


class RoleUpdateData(BaseModel):
    name: str | None = None
    permissions: list[str] = []

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str | None:
        if value is None:
            return None
        return _normalize_role_name(value)

    @field_validator("permissions", mode="before")
    @classmethod
    def validate_permission_list(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("Некорректный список разрешений")
        try:
            return sorted(validate_permissions(value))
        except UnknownPermissionError as exc:
            raise ValueError("Указано неизвестное разрешение") from exc


class RoleIdData(BaseModel):
    role_id: uuid.UUID

    @field_validator("role_id", mode="before")
    @classmethod
    def validate_role_id(cls, value: object) -> uuid.UUID:
        return _parse_uuid(value, "Выберите роль")


class OwnershipTransferData(BaseModel):
    member_id: uuid.UUID
    password: str
    confirmed: bool

    @field_validator("member_id", mode="before")
    @classmethod
    def validate_member_id(cls, value: object) -> uuid.UUID:
        return _parse_uuid(value, "Выберите участника компании")

    @field_validator("password", mode="before")
    @classmethod
    def validate_password(cls, value: object) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError("Введите пароль")
        return value

    @model_validator(mode="after")
    def validate_confirmation(self) -> Self:
        if not self.confirmed:
            raise ValueError("Подтвердите передачу владения")
        return self


class DeleteCompanyData(BaseModel):
    confirm_name: str
    password: str
    confirmed: bool

    @field_validator("confirm_name", mode="before")
    @classmethod
    def validate_confirm_name(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Введите название компании для подтверждения")
        return value.strip()

    @field_validator("password", mode="before")
    @classmethod
    def validate_password(cls, value: object) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError("Введите пароль")
        return value

    @model_validator(mode="after")
    def validate_confirmation(self) -> Self:
        if not self.confirmed:
            raise ValueError("Подтвердите удаление компании")
        return self
