"""Alembic environment for the WebMind metadata database.

Migrations are run by :mod:`webmind.storage.migrate` (``webmind migrate`` and runtime start-up), which
passes an open connection inside a transaction it controls: all pending revisions apply atomically, or
none do. There is no ``alembic.ini``; use the WebMind CLI rather than the ``alembic`` command.
"""

from __future__ import annotations

from alembic import context

from webmind.storage.models import Base

config = context.config
target_metadata = Base.metadata


def _ignore_unmanaged(obj, name, type_, reflected, compare_to) -> bool:  # noqa: ANN001
    """Keyword-index objects (FTS5 tables, the PostgreSQL ``tsv`` column) are created by the baseline's raw
    DDL, and the pgvector table by the vector store at runtime; autogenerate must not try to drop them."""
    if type_ == "table" and (name.startswith("chunks_fts") or name == "webmind_vectors"):
        return False
    if type_ == "column" and name == "tsv":
        return False
    return not (type_ == "index" and name in ("ix_chunks_tsv", "ix_webmind_vectors_hnsw", "ix_webmind_vectors_scope"))


if context.is_offline_mode():  # `webmind migrate --sql`: render SQL for review, apply nothing
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        include_object=_ignore_unmanaged,
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    connection = config.attributes.get("connection")
    if connection is None:
        raise RuntimeError("run WebMind migrations with `webmind migrate`, not the alembic command")
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        transactional_ddl=True,
        render_as_batch=connection.dialect.name == "sqlite",
        include_object=_ignore_unmanaged,
    )
    with context.begin_transaction():
        context.run_migrations()
