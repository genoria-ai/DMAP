"""add tenant and api_key tables

Revision ID: d47ab0c1e5f2
Revises: c3e1d29f8a4b
Create Date: 2026-04-17 11:45:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d47ab0c1e5f2"
down_revision: Union[str, Sequence[str], None] = "c3e1d29f8a4b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "t_tenant",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("contact_email", sa.Text(), nullable=True),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "is_deleted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["t_user.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id"),
    )
    op.create_index(op.f("ix_t_tenant_id"), "t_tenant", ["id"])
    op.create_index(op.f("ix_t_tenant_name"), "t_tenant", ["name"])
    op.create_index(op.f("ix_t_tenant_user_id"), "t_tenant", ["user_id"])

    op.create_table(
        "t_api_key",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("key_hash", sa.String(), nullable=False),
        sa.Column("key_prefix", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "is_deleted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["t_tenant.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key_hash"),
    )
    op.create_index(op.f("ix_t_api_key_id"), "t_api_key", ["id"])
    op.create_index(op.f("ix_t_api_key_tenant_id"), "t_api_key", ["tenant_id"])
    op.create_index(op.f("ix_t_api_key_key_hash"), "t_api_key", ["key_hash"])
    op.create_index("ix_t_api_key_prefix", "t_api_key", ["key_prefix"])


def downgrade() -> None:
    op.drop_index("ix_t_api_key_prefix", table_name="t_api_key")
    op.drop_index(op.f("ix_t_api_key_key_hash"), table_name="t_api_key")
    op.drop_index(op.f("ix_t_api_key_tenant_id"), table_name="t_api_key")
    op.drop_index(op.f("ix_t_api_key_id"), table_name="t_api_key")
    op.drop_table("t_api_key")

    op.drop_index(op.f("ix_t_tenant_user_id"), table_name="t_tenant")
    op.drop_index(op.f("ix_t_tenant_name"), table_name="t_tenant")
    op.drop_index(op.f("ix_t_tenant_id"), table_name="t_tenant")
    op.drop_table("t_tenant")
