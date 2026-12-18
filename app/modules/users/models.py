import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.db.base import Base


def normalize_email(email: str) -> str:
    return email.strip().lower()


def normalize_display_name(display_name: str | None) -> str | None:
    if display_name is None:
        return None
    stripped = display_name.strip()
    if not stripped:
        raise ValueError("Имя не может быть пустым")
    if len(stripped) > 50:
        raise ValueError("Имя не должно превышать 50 символов")
    return stripped


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("email", name="uq_users_email"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    @validates("email")
    def normalize_email_on_set(self, _key: str, value: str) -> str:
        return normalize_email(value)

    @validates("display_name")
    def normalize_display_name_on_set(self, _key: str, value: str | None) -> str | None:
        return normalize_display_name(value)
