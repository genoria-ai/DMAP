"""fix_run_event_created_at_default

Revision ID: b6f2c4a91e22
Revises: a8f71b2e4c0d
Create Date: 2026-04-27 20:18:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b6f2c4a91e22"
down_revision: Union[str, Sequence[str], None] = "a8f71b2e4c0d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Use dynamic timestamps and repair previously frozen event times."""
    op.alter_column(
        "t_run_event",
        "created_at",
        existing_type=sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        existing_nullable=False,
    )
    op.execute(
        """
        UPDATE t_run_event
        SET created_at = (payload->>'timestamp')::timestamptz
        WHERE payload ? 'timestamp'
          AND (payload->>'timestamp') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T'
          AND created_at < '2026-04-20'::timestamptz
        """
    )


def downgrade() -> None:
    """Remove the dynamic default."""
    op.alter_column(
        "t_run_event",
        "created_at",
        existing_type=sa.DateTime(timezone=True),
        server_default=None,
        existing_nullable=False,
    )
