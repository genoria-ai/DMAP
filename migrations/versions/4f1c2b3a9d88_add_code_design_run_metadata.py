"""add code design run metadata

Revision ID: 4f1c2b3a9d88
Revises: e91b7c4d2a55
Create Date: 2026-05-07 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "4f1c2b3a9d88"
down_revision: Union[str, Sequence[str], None] = "e91b7c4d2a55"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Persist v9 code-design workflow linkage on run rows."""

    op.add_column(
        "t_run",
        sa.Column("code_design_workflow_id", sa.String(), nullable=True),
    )
    op.add_column(
        "t_run",
        sa.Column("code_design_stage", sa.String(), nullable=True),
    )
    op.add_column(
        "t_run",
        sa.Column("code_design_run_kind", sa.String(), nullable=True),
    )
    op.add_column(
        "t_run",
        sa.Column("code_design_parent_run_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "t_run",
        sa.Column(
            "code_design_input_manifest",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "t_run",
        sa.Column(
            "code_design_output_bundle",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_t_run_code_design_parent_run_id",
        "t_run",
        "t_run",
        ["code_design_parent_run_id"],
        ["id"],
    )
    op.create_index(
        op.f("ix_t_run_code_design_workflow_id"),
        "t_run",
        ["code_design_workflow_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_run_code_design_stage"),
        "t_run",
        ["code_design_stage"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_run_code_design_run_kind"),
        "t_run",
        ["code_design_run_kind"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_run_code_design_parent_run_id"),
        "t_run",
        ["code_design_parent_run_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_t_run_code_design_parent_run_id"), table_name="t_run")
    op.drop_index(op.f("ix_t_run_code_design_run_kind"), table_name="t_run")
    op.drop_index(op.f("ix_t_run_code_design_stage"), table_name="t_run")
    op.drop_index(op.f("ix_t_run_code_design_workflow_id"), table_name="t_run")
    op.drop_constraint(
        "fk_t_run_code_design_parent_run_id",
        "t_run",
        type_="foreignkey",
    )
    op.drop_column("t_run", "code_design_output_bundle")
    op.drop_column("t_run", "code_design_input_manifest")
    op.drop_column("t_run", "code_design_parent_run_id")
    op.drop_column("t_run", "code_design_run_kind")
    op.drop_column("t_run", "code_design_stage")
    op.drop_column("t_run", "code_design_workflow_id")
