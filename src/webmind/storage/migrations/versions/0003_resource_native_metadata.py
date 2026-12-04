"""Native host ACL metadata on resources (policy model 2).

Additive: one nullable JSON column; no existing row or column changes. NULL means "not extracted yet":
the next sync re-reads such resources once to extract it (no re-chunking or re-embedding of unchanged text).

Revision ID: 0003_resource_native_metadata
Revises: 0002_sync_leases
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_resource_native_metadata"
down_revision = "0002_sync_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("resources") as batch:
        batch.add_column(sa.Column("native_metadata", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("resources") as batch:
        batch.drop_column("native_metadata")
