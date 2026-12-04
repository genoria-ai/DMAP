"""add artifact metadata and indexes

Revision ID: 7e3c2a4d9f11
Revises: f96f45fde12a
Create Date: 2026-03-04 15:20:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "7e3c2a4d9f11"
down_revision: Union[str, Sequence[str], None] = "f96f45fde12a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("t_artifact", sa.Column("checksum", sa.Text(), nullable=True))
    op.add_column("t_artifact", sa.Column("source_tool", sa.Text(), nullable=True))

    # Defensive cleanup: keep the newest row for duplicated (run_id, storage_key)
    # so unique constraint creation doesn't fail on legacy data.
    op.execute(
        """
        DELETE FROM t_artifact AS t
        USING (
            SELECT ctid
            FROM (
                SELECT
                    ctid,
                    ROW_NUMBER() OVER (
                        PARTITION BY run_id, storage_key
                        ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST
                    ) AS rn
                FROM t_artifact
                WHERE run_id IS NOT NULL
            ) ranked
            WHERE ranked.rn > 1
        ) dup
        WHERE t.ctid = dup.ctid
        """
    )

    op.create_index(
        "ix_t_artifact_session_run",
        "t_artifact",
        ["session_id", "run_id"],
        unique=False,
    )
    op.create_unique_constraint(
        "uq_t_artifact_run_storage_key",
        "t_artifact",
        ["run_id", "storage_key"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_t_artifact_run_storage_key",
        "t_artifact",
        type_="unique",
    )
    op.drop_index("ix_t_artifact_session_run", table_name="t_artifact")

    op.drop_column("t_artifact", "source_tool")
    op.drop_column("t_artifact", "checksum")
