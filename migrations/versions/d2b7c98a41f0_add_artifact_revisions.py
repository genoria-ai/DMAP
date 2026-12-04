"""add artifact revisions

Revision ID: d2b7c98a41f0
Revises: 9a1d6c2f5b77
Create Date: 2026-05-17 18:45:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d2b7c98a41f0"
down_revision: Union[str, Sequence[str], None] = "9a1d6c2f5b77"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


EDITABLE_EXTENSIONS = (
    ".md",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".py",
    ".sh",
    ".csv",
    ".tsv",
    ".xml",
    ".html",
    ".css",
    ".js",
    ".ts",
    ".toml",
    ".ini",
    ".cfg",
    ".fasta",
    ".fa",
    ".fna",
    ".gff",
    ".gff3",
    ".gtf",
    ".bed",
    ".vcf",
)


def upgrade() -> None:
    op.add_column("t_artifact", sa.Column("root_artifact_id", sa.UUID(), nullable=True))
    op.add_column("t_artifact", sa.Column("parent_artifact_id", sa.UUID(), nullable=True))
    op.add_column(
        "t_artifact",
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "t_artifact",
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column(
        "t_artifact",
        sa.Column("editable", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column("t_artifact", sa.Column("artifact_role", sa.Text(), nullable=True))
    op.add_column("t_artifact", sa.Column("artifact_stage", sa.Text(), nullable=True))
    op.add_column("t_artifact", sa.Column("validation_status", sa.Text(), nullable=True))
    op.add_column("t_artifact", sa.Column("validation_findings", sa.Text(), nullable=True))

    op.create_index(
        "ix_t_artifact_root_artifact_id",
        "t_artifact",
        ["root_artifact_id"],
        unique=False,
    )
    op.create_index(
        "ix_t_artifact_parent_artifact_id",
        "t_artifact",
        ["parent_artifact_id"],
        unique=False,
    )
    op.create_foreign_key(
        "fk_t_artifact_root_artifact_id",
        "t_artifact",
        "t_artifact",
        ["root_artifact_id"],
        ["id"],
    )
    op.create_foreign_key(
        "fk_t_artifact_parent_artifact_id",
        "t_artifact",
        "t_artifact",
        ["parent_artifact_id"],
        ["id"],
    )

    op.execute("UPDATE t_artifact SET root_artifact_id = id WHERE root_artifact_id IS NULL")
    editable_suffix_sql = " OR ".join(
        f"lower(file_name) LIKE '%{suffix}'" for suffix in EDITABLE_EXTENSIONS
    )
    op.execute(
        f"""
        UPDATE t_artifact
        SET editable = CASE WHEN {editable_suffix_sql} THEN true ELSE false END
        """
    )


def downgrade() -> None:
    op.drop_constraint("fk_t_artifact_parent_artifact_id", "t_artifact", type_="foreignkey")
    op.drop_constraint("fk_t_artifact_root_artifact_id", "t_artifact", type_="foreignkey")
    op.drop_index("ix_t_artifact_parent_artifact_id", table_name="t_artifact")
    op.drop_index("ix_t_artifact_root_artifact_id", table_name="t_artifact")
    op.drop_column("t_artifact", "validation_findings")
    op.drop_column("t_artifact", "validation_status")
    op.drop_column("t_artifact", "artifact_stage")
    op.drop_column("t_artifact", "artifact_role")
    op.drop_column("t_artifact", "editable")
    op.drop_column("t_artifact", "is_current")
    op.drop_column("t_artifact", "revision")
    op.drop_column("t_artifact", "parent_artifact_id")
    op.drop_column("t_artifact", "root_artifact_id")
