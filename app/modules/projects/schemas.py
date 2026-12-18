import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

MAX_PROJECT_NAME_LENGTH = 100
MIN_PROJECT_NAME_LENGTH = 2
MAX_PROJECT_DESCRIPTION_LENGTH = 2000
Visibility = Literal["open", "private"]


def _normalize_project_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Укажите название проекта")
    normalized = value.strip()
    if len(normalized) < MIN_PROJECT_NAME_LENGTH:
        raise ValueError("Название проекта должно содержать не менее 2 символов")
    if len(normalized) > MAX_PROJECT_NAME_LENGTH:
        raise ValueError("Название проекта должно содержать не более 100 символов")
    return normalized


def _normalize_project_description(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Некорректное описание проекта")
    normalized = value.strip()
    if not normalized:
        return None
    if len(normalized) > MAX_PROJECT_DESCRIPTION_LENGTH:
        raise ValueError("Описание проекта должно содержать не более 2000 символов")
    return normalized


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None
    visibility: Visibility = "open"

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str:
        return _normalize_project_name(value)

    @field_validator("description", mode="before")
    @classmethod
    def validate_description(cls, value: object) -> str | None:
        return _normalize_project_description(value)


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    visibility: Visibility | None = None

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str | None:
        if value is None:
            return None
        return _normalize_project_name(value)

    @field_validator("description", mode="before")
    @classmethod
    def validate_description(cls, value: object) -> str | None:
        return _normalize_project_description(value)


class ProjectDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_name: str

    @field_validator("confirm_name", mode="before")
    @classmethod
    def validate_confirm_name(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Введите название проекта для подтверждения")
        return value.strip()


class ProjectMemberCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_member_id: uuid.UUID


class ProjectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    name: str
    description: str | None
    visibility: Visibility
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None


class ProjectMemberResponse(BaseModel):
    project_id: uuid.UUID
    company_member_id: uuid.UUID
    user_id: uuid.UUID
    display_label: str
    role_name: str
    joined_at: datetime


class ProjectMemberAdded(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    project_id: uuid.UUID
    company_member_id: uuid.UUID
    company_id: uuid.UUID
    joined_at: datetime
