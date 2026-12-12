"""Alembic's environment for the catalog's revisions: run on the connection :func:`catalog.core.schema.migrate` opened,
inside the transaction it holds the advisory lock in, so every pending revision commits together or not at all, and the
floor each declares with it (:func:`catalog.core.schema.record_floor`).

Alembic sets ``context.config`` only while it runs a migration, so a module imported outside one (a walk over the
package's modules) runs nothing.
"""

from collections.abc import Callable, Collection, Mapping
from typing import cast

from alembic import context
from alembic.config import Config
from alembic.runtime.migration import MigrationContext, MigrationInfo
from sqlalchemy import Connection

from catalog.core.schema import record_floor
from lakehouse.database import SCHEMA


def _on_version_apply(*, ctx: MigrationContext, step: MigrationInfo, heads: Collection[object], run_args: Mapping[str, object]) -> None:
    """Alembic's hook after each revision applied: the floor it declares."""
    del heads, run_args
    record_floor(ctx=ctx, step=step)


#: Alembic calls the hook with its four arguments by name (``alembic.runtime.migration.MigrationContext.run_migrations``,
#: alembic 1.20.1), while its stub types it as positional; the hook is keyword-only, so a call by position fails loudly.
_HOOK = cast("Callable[[MigrationContext, MigrationInfo, Collection[object], Mapping[str, object]], None]", _on_version_apply)


def _run(config: Config) -> None:
    connection = config.attributes.get("connection")
    if not isinstance(connection, Connection):
        raise TypeError("the catalog's revisions run only on the connection catalog.core.schema.migrate opens")
    context.configure(connection=connection, version_table_schema=SCHEMA, transaction_per_migration=False, on_version_apply=_HOOK)
    with context.begin_transaction():
        context.run_migrations()


if isinstance(config := getattr(context, "config", None), Config):
    _run(config)
