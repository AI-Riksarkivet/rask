"""Alembic's environment for the catalog's revisions.

They run on the connection and in the transaction of `catalog.core.schema.migrate`, which holds an advisory lock, so every
pending revision commits or none does. Imported outside a migration, this module runs nothing.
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
    """Record, after each revision, the oldest image it says the schema still serves."""
    del heads, run_args
    record_floor(ctx=ctx, step=step)


#: Alembic 1.20.1 calls the hook with its arguments by name, and its stub wrongly types them as positional.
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
