"""The command `python -m catalog.schema migrate|wait`: migrate the catalog's database, or wait until it is migrated.

It exits 0 and prints the revision the database holds, or exits 1 and prints one line with the reason. On SIGTERM the
migration is rolled back and its database credential revoked; a process killed outright leaves the credential valid until
its lease ends.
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
    """Run the command `argv` names, and return the process's exit status."""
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
        # Never print the exception itself: SQLAlchemy adds the statement and its parameters, which may be data.
        said = refusal(refused.orig) if isinstance(refused.orig, psycopg.Error) else f"the catalog's database refused: {type(refused.orig).__name__}"
        sys.stderr.write(f"{said}\n")
        return 1
    sys.stdout.write(f"the catalog's database schema is at revision {revision}\n")
    return 0


async def _stopped_by_sigterm[T](run: Coroutine[object, object, T]) -> T:
    """The result of `run`, which SIGTERM cancels instead of ending the process, so its cleanup runs."""
    task = asyncio.ensure_future(run)
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        return await task
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
