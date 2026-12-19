"""Baseline schema: the five existing DataLens tables.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-19

This revision reproduces the schema that ``app/models.py`` defines today:
users, datasets, analysis_jobs, share_links and secret_values, with their
foreign keys, indexes, uniqueness rules, nullability and defaults. It is
written explicitly rather than calling ``create_all`` so every object is
reviewable.

It does not add the deferred ``client_sessions`` table and does not repair
drifted legacy databases. An existing database that lacks
``share_links.creator_key_hash``, ``share_links.size_bytes``, the
``ix_share_links_expires_at`` index or the ``secret_values`` table fails the
CLI's stamp verification instead of being silently stamped.

``downgrade()`` exists for disposable development and test databases only. It
DROPS ALL FIVE TABLES AND THEIR DATA. The migration CLI never calls it
automatically; running ``alembic downgrade`` or ``downgrade base`` against a
real database destroys its contents.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

# Same portable type as app.models.JSON_VALUE: JSONB on PostgreSQL, JSON
# everywhere else.
JSON_VALUE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "datasets",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=512), nullable=False),
        sa.Column("original_filename", sa.String(length=512), nullable=False),
        sa.Column("file_format", sa.String(length=64), nullable=False),
        sa.Column("storage_uri", sa.Text(), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("column_count", sa.Integer(), nullable=False),
        sa.Column("metadata", JSON_VALUE, nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name="fk_datasets_owner_id_users",
            ondelete="cascade",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_datasets"),
    )
    op.create_index("ix_datasets_owner_id", "datasets", ["owner_id"], unique=False)

    op.create_table(
        "analysis_jobs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("dataset_id", sa.String(length=36), nullable=True),
        sa.Column("job_type", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'created'"),
            nullable=False,
        ),
        sa.Column("progress", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("current_stage", sa.Text(), nullable=True),
        sa.Column("config", JSON_VALUE, nullable=False),
        sa.Column("result_reference", JSON_VALUE, nullable=True),
        sa.Column("error_info", JSON_VALUE, nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["datasets.id"],
            name="fk_analysis_jobs_dataset_id_datasets",
            ondelete="set null",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name="fk_analysis_jobs_owner_id_users",
            ondelete="cascade",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_analysis_jobs"),
    )
    op.create_index(
        "ix_analysis_jobs_dataset_id", "analysis_jobs", ["dataset_id"], unique=False
    )
    op.create_index(
        "ix_analysis_jobs_owner_id", "analysis_jobs", ["owner_id"], unique=False
    )

    op.create_table(
        "share_links",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("token", sa.String(length=128), nullable=False),
        sa.Column("owner_id", sa.String(length=36), nullable=True),
        sa.Column("dataset_id", sa.String(length=36), nullable=True),
        sa.Column("result_reference", JSON_VALUE, nullable=False),
        sa.Column("revoke_token_hash", sa.String(length=64), nullable=False),
        sa.Column("creator_key_hash", sa.String(length=64), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("access", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["datasets.id"],
            name="fk_share_links_dataset_id_datasets",
            ondelete="set null",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name="fk_share_links_owner_id_users",
            ondelete="set null",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_share_links"),
    )
    op.create_index(
        "ix_share_links_token", "share_links", ["token"], unique=True
    )
    op.create_index(
        "ix_share_links_owner_id", "share_links", ["owner_id"], unique=False
    )
    op.create_index(
        "ix_share_links_dataset_id", "share_links", ["dataset_id"], unique=False
    )
    op.create_index(
        "ix_share_links_creator_key_hash",
        "share_links",
        ["creator_key_hash"],
        unique=False,
    )
    op.create_index(
        "ix_share_links_expires_at", "share_links", ["expires_at"], unique=False
    )

    op.create_table(
        "secret_values",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("description", sa.String(length=512), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("name", name="pk_secret_values"),
    )


def downgrade() -> None:
    """Drop all five tables and their data. Disposable databases only."""
    op.drop_table("secret_values")

    op.drop_index("ix_share_links_expires_at", table_name="share_links")
    op.drop_index("ix_share_links_creator_key_hash", table_name="share_links")
    op.drop_index("ix_share_links_dataset_id", table_name="share_links")
    op.drop_index("ix_share_links_owner_id", table_name="share_links")
    op.drop_index("ix_share_links_token", table_name="share_links")
    op.drop_table("share_links")

    op.drop_index("ix_analysis_jobs_owner_id", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_dataset_id", table_name="analysis_jobs")
    op.drop_table("analysis_jobs")

    op.drop_index("ix_datasets_owner_id", table_name="datasets")
    op.drop_table("datasets")

    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")
