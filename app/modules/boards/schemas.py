import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _normalize_column_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Укажите название колонки")
    normalized = value.strip()
    if not normalized:
        raise ValueError("Название колонки не может быть пустым")
    if len(normalized) > 50:
        raise ValueError("Название колонки должно содержать не более 50 символов")
    return normalized


class ColumnCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    is_completed: bool = False
    expected_board_version: int = Field(ge=1)

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str:
        return _normalize_column_name(value)


class ColumnUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    is_completed: bool | None = None
    expected_board_version: int = Field(ge=1)

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str | None:
        if value is None:
            return None
        return _normalize_column_name(value)


class ColumnMove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position: int = Field(ge=0)
    expected_board_version: int = Field(ge=1)


class ColumnResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    board_id: uuid.UUID
    name: str
    position: int
    is_completed: bool
    created_at: datetime
    updated_at: datetime
    board_version: int = 0


class BoardTaskSummary(BaseModel):
    id: uuid.UUID
    column_id: uuid.UUID
    title: str
    priority: Literal["low", "normal", "high", "urgent"]
    due_date: date | None = None
    assignee_member_id: uuid.UUID | None = None
    assignee_label: str | None = None
    position: int
    version: int
    completed_at: datetime | None = None


class BoardColumnResponse(BaseModel):
    id: uuid.UUID
    name: str
    position: int
    is_completed: bool
    tasks: list[BoardTaskSummary]


class BoardResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    version: int
    updated_at: datetime
    columns: list[BoardColumnResponse]
    project_name: str = ""
    project_visibility: Literal["open", "private"] = "open"
    project_archived: bool = False
    today: date | None = None
    permissions: dict[str, bool] = Field(default_factory=dict)
