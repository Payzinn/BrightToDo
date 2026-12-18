"""create companies and memberships

Revision ID: d91105109334
Revises: b6dc8b62e6ae
Create Date: 2026-12-18 23:55:43.009512

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d91105109334"
down_revision: str | Sequence[str] | None = "b6dc8b62e6ae"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("users", sa.Column("display_name", sa.String(length=50), nullable=True))

    op.create_table(
        "companies",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("owner_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_companies_owner_id", "companies", ["owner_id"], unique=False)

    op.create_table(
        "company_roles",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("system_key", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_id", "system_key", name="uq_company_roles_company_system_key"),
        sa.UniqueConstraint("id", "company_id", name="uq_company_roles_id_company"),
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_company_roles_company_name_lower "
        "ON company_roles (company_id, lower(name))"
    )

    op.create_table(
        "company_members",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("role_id", sa.UUID(), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["role_id", "company_id"],
            ["company_roles.id", "company_roles.company_id"],
            name="fk_company_members_role_company",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_id", "user_id", name="uq_company_members_company_user"),
    )
    op.create_index("ix_company_members_role_id", "company_members", ["role_id"], unique=False)
    op.create_index("ix_company_members_user_id", "company_members", ["user_id"], unique=False)

    op.create_table(
        "company_invitations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=False),
        sa.Column("role_id", sa.UUID(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_by", sa.UUID(), nullable=True),
        sa.ForeignKeyConstraint(["accepted_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["role_id", "company_id"],
            ["company_roles.id", "company_roles.company_id"],
            name="fk_company_invitations_role_company",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_company_invitations_token_hash"),
    )
    op.create_index(
        "ix_company_invitations_company_id_created_at",
        "company_invitations",
        ["company_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_company_invitations_role_id",
        "company_invitations",
        ["role_id"],
        unique=False,
    )

    op.create_table(
        "company_role_permissions",
        sa.Column("role_id", sa.UUID(), nullable=False),
        sa.Column("permission", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["role_id"], ["company_roles.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("role_id", "permission"),
    )

    op.create_foreign_key(
        "fk_companies_owner_membership",
        "companies",
        "company_members",
        ["id", "owner_id"],
        ["company_id", "user_id"],
        deferrable=True,
        initially="DEFERRED",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "fk_companies_owner_membership",
        "companies",
        type_="foreignkey",
    )
    op.drop_table("company_role_permissions")
    op.drop_table("company_invitations")
    op.drop_table("company_members")
    op.drop_table("company_roles")
    op.drop_table("companies")
    op.drop_column("users", "display_name")
