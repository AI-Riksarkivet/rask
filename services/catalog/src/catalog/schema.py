"""``python -m catalog.schema migrate|wait``: the catalog's database schema, from the release.

``migrate`` is the release's migration Job, as the migrator role (:func:`catalog.core.schema.migrate`); ``wait`` is the
catalog pod's init step, as the catalog's role (:func:`catalog.core.schema.wait`). Each exits 0 with the revision the
database holds, and 1 with the reason it refused, on one line an operator reads in the pod's log.

A command stopped by SIGTERM (the Job's deadline, an eviction, a drain) unwinds as it does on any other failure before
the process ends: the migration's transaction rolls back, its connections close and its store login is ended, which ends
the credential the store issued it. Only a process killed outright leaves that credential to live out its lease.
"""

import asyncio
import signal
import sys
from collections.abc import Coroutine

import psycopg
from lance_namespace import InternalError, ServiceUnavailableError
from sqlalchemy import exc as sa_exc

from catalog.core.schema import MigrateSettings, SchemaMismatchError, SchemaSettings, migrate, wait
from lakehouse.database import refusal


_USAGE = "usage: python -m catalog.schema migrate|wait\n"
_STOPPED = "stopped (SIGTERM) before it finished: what it had not committed was rolled back\n"


def main(argv: list[str]) -> int:
    """Run the command ``argv`` names, and return the process's exit status."""
    match argv:
        case ["migrate"]:
            run = migrate(MigrateSettings())
        case ["wait"]:
            run = wait(SchemaSettings())
        case _:
            sys.stderr.write(_USAGE)
            return 2
    try:
        revision = asyncio.run(_stopped_by_sigterm(run))
    except asyncio.CancelledError:
        sys.stderr.write(_STOPPED)
        return 1
    except (SchemaMismatchError, ServiceUnavailableError, InternalError) as refused:
        sys.stderr.write(f"{refused}\n")
        return 1
    except sa_exc.DBAPIError as refused:
        # The migration's own engine answers in SQLAlchemy's terms: named as every refusal is (`lakehouse.database.refusal`),
        # never with the statement, the parameters SQLAlchemy appends or a detail quoting what a revision bound.
        said = refusal(refused.orig) if isinstance(refused.orig, psycopg.Error) else f"the catalog's database refused: {type(refused.orig).__name__}"
        sys.stderr.write(f"{said}\n")
        return 1
    sys.stdout.write(f"the catalog's database schema is at revision {revision}\n")
    return 0


async def _stopped_by_sigterm[T](run: Coroutine[object, object, T]) -> T:
    """``run``, cancelled when SIGTERM arrives, so every block it holds open ends as on a failure; SIGTERM's own effect
    comes back once it ends."""
    task = asyncio.ensure_future(run)
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        return await task
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
