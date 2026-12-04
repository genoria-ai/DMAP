"""add release attestation and execution segment binding to runs

Revision ID: 3f8a1c2d9e77
Revises: d2b7c98a41f0
Create Date: 2026-08-30 21:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "3f8a1c2d9e77"
down_revision: Union[str, Sequence[str], None] = "d2b7c98a41f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "t_run",
        sa.Column("execution_segment_id", sa.UUID(), nullable=True),
    )
    op.add_column(
        "t_run",
        sa.Column(
            "release_attestation",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("t_run", "release_attestation")
    op.drop_column("t_run", "execution_segment_id")
