import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_TASK_TITLE_LENGTH = 150
MAX_TASK_DESCRIPTION_LENGTH = 10000
Priority = Literal["low", "normal", "high", "urgent"]


def _normalize_title(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Укажите название задачи")
    normalized = value.strip()
    if not normalized:
        raise ValueError("Название задачи не может быть пустым")
    if len(normalized) > MAX_TASK_TITLE_LENGTH:
        raise ValueError("Название задачи должно содержать не более 150 символов")
    return normalized


def _normalize_description(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Некорректное описание задачи")
    if len(value) > MAX_TASK_DESCRIPTION_LENGTH:
        raise ValueError("Описание задачи должно содержать не более 10000 символов")
    return value


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    description: str | None = None
    column_id: uuid.UUID | None = None
    assignee_member_id: uuid.UUID | None = None
    priority: Priority = "normal"
    due_date: date | None = None

    @field_validator("title", mode="before")
    @classmethod
    def validate_title(cls, value: object) -> str:
        return _normalize_title(value)

    @field_validator("description", mode="before")
    @classmethod
    def validate_description(cls, value: object) -> str | None:
        return _normalize_description(value)


class TaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    description: str | None = None
    priority: Priority | None = None
    due_date: date | None = None
    expected_task_version: int = Field(ge=1)

    @field_validator("title", mode="before")
    @classmethod
    def validate_title(cls, value: object) -> str | None:
        if value is None:
            return None
        return _normalize_title(value)

    @field_validator("description", mode="before")
    @classmethod
    def validate_description(cls, value: object) -> str | None:
        return _normalize_description(value)


class TaskAssignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignee_member_id: uuid.UUID | None = None
    expected_task_version: int = Field(ge=1)


class TaskMoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_column_id: uuid.UUID
    target_position: int = Field(ge=0)
    expected_task_version: int = Field(ge=1)
    expected_board_version: int = Field(ge=1)
    target_prev_task_id: uuid.UUID | None = None
    target_next_task_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def validate_target_anchors(self) -> "TaskMoveRequest":
        has_prev = "target_prev_task_id" in self.model_fields_set
        has_next = "target_next_task_id" in self.model_fields_set
        if has_prev != has_next:
            raise ValueError("Укажите оба соседних идентификатора или ни одного")
        if (
            self.target_prev_task_id is not None
            and self.target_prev_task_id == self.target_next_task_id
        ):
            raise ValueError("Соседние идентификаторы должны различаться")
        return self


class TaskDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: bool = False
    confirm_title: str | None = None
    expected_task_version: int = Field(ge=1)


class TaskArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_task_version: int = Field(ge=1)


class TaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    board_id: uuid.UUID
    column_id: uuid.UUID
    title: str
    description: str | None
    creator_id: uuid.UUID
    assignee_member_id: uuid.UUID | None
    priority: Priority
    due_date: date | None
    position: int
    version: int
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    archived_at: datetime | None
    board_version: int = 0


class MovedTaskResult(BaseModel):
    id: uuid.UUID
    column_id: uuid.UUID
    position: int
    version: int


class TaskMoveResponse(BaseModel):
    task_id: uuid.UUID
    project_id: uuid.UUID
    board_id: uuid.UUID
    board_version: int
    task_version: int
    column_id: uuid.UUID
    position: int
    completed_at: datetime | None
    affected_tasks: list[MovedTaskResult] = Field(default_factory=list)


class ArchivedTaskSummary(BaseModel):
    id: uuid.UUID
    column_id: uuid.UUID
    title: str
    priority: Priority
    due_date: date | None = None
    assignee_member_id: uuid.UUID | None = None
    assignee_label: str | None = None
    position: int
    version: int
    completed_at: datetime | None = None
    archived_at: datetime


class ArchivedTaskListResponse(BaseModel):
    items: list[ArchivedTaskSummary]
    total: int
    limit: int
    offset: int


class TaskEventResponse(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    actor_id: uuid.UUID | None
    actor_label: str | None = None
    event_type: str
    created_at: datetime
    changes: dict[str, object]


class TaskHistoryResponse(BaseModel):
    items: list[TaskEventResponse]
    total: int
    limit: int
    offset: int
