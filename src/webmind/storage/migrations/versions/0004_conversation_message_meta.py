"""Citations and navigation on stored conversation messages.

Additive: one nullable JSON column; no existing row or column changes. NULL means "no metadata" (every message
written before this revision). Stored citations are never trusted at read time: they are re-authorized against the
reader's current access (see ``webmind.intelligence.history``).

Revision ID: 0004_conversation_message_meta
Revises: 0003_resource_native_metadata
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_conversation_message_meta"
down_revision = "0003_resource_native_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("conversation_messages") as batch:
        batch.add_column(sa.Column("meta", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("conversation_messages") as batch:
        batch.drop_column("meta")
