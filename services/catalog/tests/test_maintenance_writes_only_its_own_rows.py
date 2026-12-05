"""Maintenance's base role writes its own rows in the catalog's database and no governance row (ADR 0230 §9): the
catalog's revisions grant it the due list and the cadence stamps (``rask.maintenance_due``, ``rask.cadence_stamps``) and
``SELECT`` on what it judges by, so a pod holding its credential can neither change a policy, which may be a legal hold,
nor a warehouse, a table's row or its trash. Of the events owed the bus it may insert an ``owed`` row and nothing else:
it reads, settles and deletes none, and a row in any other state is refused, so the catalog's relay alone publishes.
The catalog's role reads the due list for its door and writes none of it.

Each statement runs as the pods run theirs: logged in on a credential the store's database engine issued, acting as the
base role from the session's start (``lakehouse.database``). A write is asked of no row (``WHERE false``), so the server
judges the privilege and no constraint; an event is inserted for real, with the transaction rolled back, so the row's
identity and constraints are judged too.
"""

from typing import Final, LiteralString

import psycopg
from psycopg.conninfo import make_conninfo

from tests.database_credentials import CredentialIssuer
from tests.postgres_server import ROLES, PostgresDatabase


_ANSWERED: Final = "answered"
#: The server's SQLSTATE for a statement the session's role holds no privilege for.
_REFUSED: Final = "42501"

#: Maintenance's own rows, which it writes.
_ITS_OWN: Final[tuple[LiteralString, ...]] = (
    "INSERT INTO rask.maintenance_due SELECT gen_random_uuid(), '{}'::jsonb WHERE false",
    "UPDATE rask.maintenance_due SET due = due WHERE false",
    "DELETE FROM rask.maintenance_due WHERE false",
    "INSERT INTO rask.cadence_stamps SELECT gen_random_uuid(), 'd', 'p', now() WHERE false",
    "UPDATE rask.cadence_stamps SET maintained_at = maintained_at WHERE false",
    "DELETE FROM rask.cadence_stamps WHERE false",
    "SELECT count(*) FROM rask.maintenance_policies",
    "INSERT INTO rask.events_owed (event_id, topic, body, state) VALUES ('e', 'lineage', '{}', 'owed')",
)
#: The governance rows the catalog alone writes, and records maintenance never reads.
_NOT_ITS_OWN: Final[tuple[LiteralString, ...]] = (
    "INSERT INTO rask.maintenance_policies SELECT 'table', 'k', 'n' WHERE false",
    "UPDATE rask.maintenance_policies SET name = name WHERE false",
    "DELETE FROM rask.maintenance_policies WHERE false",
    "UPDATE rask.warehouses SET id = id WHERE false",
    "UPDATE rask.governed_objects SET protected = protected WHERE false",
    "DELETE FROM rask.governed_objects WHERE false",
    "SELECT count(*) FROM rask.contracts",
    "SELECT count(*) FROM rask.roles",
    "SELECT count(*) FROM rask.principals",
    "SELECT count(*) FROM rask.events_owed",
    "UPDATE rask.events_owed SET state = state WHERE false",
    "DELETE FROM rask.events_owed WHERE false",
    "INSERT INTO rask.events_owed (event_id, topic, body, state, settled_at) VALUES ('e', 'lineage', '{}', 'sent', now())",
)
#: The catalog reads the due list for its door, and writes neither of maintenance's tables.
_THE_CATALOG_READS: Final = "SELECT count(*) FROM rask.maintenance_due"
_THE_CATALOG_DOES_NOT_WRITE: Final[tuple[LiteralString, ...]] = (
    "DELETE FROM rask.maintenance_due WHERE false",
    "UPDATE rask.cadence_stamps SET maintained_at = maintained_at WHERE false",
    "SELECT count(*) FROM rask.cadence_stamps",
)


def _answer(conninfo: str, statement: LiteralString) -> str:
    """``_ANSWERED``, or the SQLSTATE the server refused ``statement`` with; nothing it does is kept."""
    with psycopg.connect(conninfo) as session:
        try:
            session.execute(statement)
        except psycopg.Error as refused:
            return refused.sqlstate or type(refused).__name__
        finally:
            session.rollback()
    return _ANSWERED


def _as(postgres_database: PostgresDatabase, issue_credential: CredentialIssuer, base: str) -> str:
    credential = issue_credential(base)
    return make_conninfo(postgres_database.url, user=credential.username, password=credential.password, options=f"-c role={base}")


def test_maintenance_writes_only_its_own_rows_and_the_catalog_reads_its_due_list(
    postgres_database: PostgresDatabase, issue_credential: CredentialIssuer
) -> None:
    maintenance = _as(postgres_database, issue_credential, ROLES.maintenance)
    catalog = _as(postgres_database, issue_credential, ROLES.catalog)

    answers = {
        "maintenance": {statement: _answer(maintenance, statement) for statement in (*_ITS_OWN, *_NOT_ITS_OWN)},
        "catalog": {statement: _answer(catalog, statement) for statement in (_THE_CATALOG_READS, *_THE_CATALOG_DOES_NOT_WRITE)},
    }

    assert answers == {
        "maintenance": dict.fromkeys(_ITS_OWN, _ANSWERED) | dict.fromkeys(_NOT_ITS_OWN, _REFUSED),
        "catalog": {_THE_CATALOG_READS: _ANSWERED} | dict.fromkeys(_THE_CATALOG_DOES_NOT_WRITE, _REFUSED),
    }
