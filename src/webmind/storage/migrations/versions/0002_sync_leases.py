"""Sync leases: one live owner per source sync (and per scheduler leader) across processes.

Additive: creates one new, empty table; no existing table or row is changed.

Revision ID: 0002_sync_leases
Revises: 0001_baseline
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_sync_leases"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sync_leases",
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("owner", sa.String(length=128), nullable=True),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.String(length=32), nullable=True),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_index(op.f("ix_sync_leases_job_id"), "sync_leases", ["job_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_sync_leases_job_id"), table_name="sync_leases")
    op.drop_table("sync_leases")
