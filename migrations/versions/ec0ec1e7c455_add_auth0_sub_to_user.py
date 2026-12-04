"""add_auth0_sub_to_user

Revision ID: ec0ec1e7c455
Revises: 8c7a9e4d21b1
Create Date: 2026-02-26 15:05:56.055124

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel

# revision identifiers, used by Alembic.
revision: str = "ec0ec1e7c455"
down_revision: Union[str, Sequence[str], None] = "8c7a9e4d21b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "t_user",
        sa.Column("auth0_sub", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
    )
    op.create_index(op.f("ix_t_user_auth0_sub"), "t_user", ["auth0_sub"], unique=True)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_t_user_auth0_sub"), table_name="t_user")
    op.drop_column("t_user", "auth0_sub")
