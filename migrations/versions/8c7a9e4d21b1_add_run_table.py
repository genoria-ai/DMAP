"""add_run_table

Revision ID: 8c7a9e4d21b1
Revises: 5b89613a93de
Create Date: 2026-02-09 12:05:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


# revision identifiers, used by Alembic.
revision: str = "8c7a9e4d21b1"
down_revision: Union[str, Sequence[str], None] = "5b89613a93de"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "t_run",
        sa.Column(
            "is_deleted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("stop_reason", sa.Text(), nullable=True),
        sa.Column("stopped_by", sa.Uuid(), nullable=True),
        sa.Column("sandbox_policy", sa.Text(), nullable=True),
        sa.Column("sandbox_paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sandbox_resume_deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["session_id"], ["t_session.id"]),
        sa.ForeignKeyConstraint(["stopped_by"], ["t_user.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["t_user.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_t_run_id"), "t_run", ["id"], unique=False)
    op.create_index(op.f("ix_t_run_run_id"), "t_run", ["run_id"], unique=True)
    op.create_index(op.f("ix_t_run_session_id"), "t_run", ["session_id"], unique=False)
    op.create_index(op.f("ix_t_run_user_id"), "t_run", ["user_id"], unique=False)
    op.create_index(op.f("ix_t_run_stopped_by"), "t_run", ["stopped_by"], unique=False)
    op.create_index(op.f("ix_t_run_status"), "t_run", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_t_run_status"), table_name="t_run")
    op.drop_index(op.f("ix_t_run_stopped_by"), table_name="t_run")
    op.drop_index(op.f("ix_t_run_user_id"), table_name="t_run")
    op.drop_index(op.f("ix_t_run_session_id"), table_name="t_run")
    op.drop_index(op.f("ix_t_run_run_id"), table_name="t_run")
    op.drop_index(op.f("ix_t_run_id"), table_name="t_run")
    op.drop_table("t_run")
