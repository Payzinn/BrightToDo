"""defer board and task positions

Revision ID: 3833f021264a
Revises: c17ba3cdce12
Create Date: 2026-12-19 13:01:49.954540

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3833f021264a"
down_revision: str | Sequence[str] | None = "c17ba3cdce12"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "tasks",
        sa.Column(
            "active_position",
            sa.Integer(),
            sa.Computed(
                "CASE WHEN archived_at IS NULL THEN position ELSE NULL END",
                persisted=True,
            ),
            nullable=True,
        ),
    )
    op.drop_index(
        op.f("uq_tasks_column_position_active"),
        table_name="tasks",
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_unique_constraint(
        "uq_tasks_column_position_active",
        "tasks",
        ["column_id", "active_position"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.drop_constraint(
        "uq_board_columns_board_position",
        "board_columns",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_board_columns_board_position",
        "board_columns",
        ["board_id", "position"],
        deferrable=True,
        initially="DEFERRED",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "uq_board_columns_board_position",
        "board_columns",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_board_columns_board_position",
        "board_columns",
        ["board_id", "position"],
    )
    op.drop_constraint(
        "uq_tasks_column_position_active",
        "tasks",
        type_="unique",
    )
    op.create_index(
        op.f("uq_tasks_column_position_active"),
        "tasks",
        ["column_id", "position"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.drop_column("tasks", "active_position")
