"""add biosafety_snapshot to t_run

Revision ID: e91b7c4d2a55
Revises: b6f2c4a91e22
Create Date: 2026-04-30 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "e91b7c4d2a55"
down_revision: Union[str, Sequence[str], None] = "b6f2c4a91e22"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Persist the terminal run biosafety snapshot for audit traceability."""
    op.add_column(
        "t_run",
        sa.Column(
            "biosafety_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("t_run", "biosafety_snapshot")
