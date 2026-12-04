"""add usage fields and usage_log table

Revision ID: c3e1d29f8a4b
Revises: 7e3c2a4d9f11
Create Date: 2026-04-17 10:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c3e1d29f8a4b"
down_revision: Union[str, Sequence[str], None] = "7e3c2a4d9f11"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Aggregate usage fields on t_run.
    op.add_column(
        "t_run",
        sa.Column("llm_input_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "t_run",
        sa.Column("llm_output_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "t_run",
        sa.Column("llm_calls", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "t_run",
        sa.Column("tool_calls", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "t_run",
        sa.Column("sandbox_compute_ms", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "t_run",
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
    )

    # Detailed t_usage_log table.
    op.create_table(
        "t_usage_log",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("event_type", sa.String(length=50), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=True),
        sa.Column("node_name", sa.String(length=100), nullable=True),
        sa.Column("tool_name", sa.String(length=100), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["run_id"], ["t_run.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_usage_log_run_id", "t_usage_log", ["run_id"])
    op.create_index("idx_usage_log_created_at", "t_usage_log", ["created_at"])
    op.create_index(op.f("ix_t_usage_log_id"), "t_usage_log", ["id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_t_usage_log_id"), table_name="t_usage_log")
    op.drop_index("idx_usage_log_created_at", table_name="t_usage_log")
    op.drop_index("idx_usage_log_run_id", table_name="t_usage_log")
    op.drop_table("t_usage_log")

    op.drop_column("t_run", "duration_ms")
    op.drop_column("t_run", "sandbox_compute_ms")
    op.drop_column("t_run", "tool_calls")
    op.drop_column("t_run", "llm_calls")
    op.drop_column("t_run", "llm_output_tokens")
    op.drop_column("t_run", "llm_input_tokens")
