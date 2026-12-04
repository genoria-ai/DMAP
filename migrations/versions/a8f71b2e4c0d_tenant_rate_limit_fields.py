"""tenant rate limit fields

Revision ID: a8f71b2e4c0d
Revises: d47ab0c1e5f2
Create Date: 2026-04-17 13:25:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a8f71b2e4c0d"
down_revision: Union[str, Sequence[str], None] = "d47ab0c1e5f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "t_tenant",
        sa.Column(
            "requests_per_minute",
            sa.Integer(),
            nullable=False,
            server_default="60",
        ),
    )
    op.add_column(
        "t_tenant",
        sa.Column(
            "max_concurrent_runs",
            sa.Integer(),
            nullable=False,
            server_default="5",
        ),
    )


def downgrade() -> None:
    op.drop_column("t_tenant", "max_concurrent_runs")
    op.drop_column("t_tenant", "requests_per_minute")
