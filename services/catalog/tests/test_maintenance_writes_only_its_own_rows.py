"""What maintenance's role and the catalog's role may each do in the catalog's database.

A pod holding maintenance's credential must not change a policy, which may be a legal hold. It may add an event owed to
the bus and nothing more, so the catalog's relay alone publishes. A write is asked of no row (`WHERE false`), so the
server judges the privilege alone; the event is inserted for real and rolled back.
"""

from typing import Final, LiteralString

import psycopg
from psycopg.conninfo import make_conninfo

from tests.database_credentials import CredentialIssuer
from tests.postgres_server import ROLES, PostgresDatabase


_ANSWERED: Final = "answered"
#: The server's SQLSTATE for a statement the session's role holds no privilege for.
_REFUSED: Final = "42501"

#: Maintenance's own rows, which it writes, and the policies it reads.
_ITS_OWN: Final[tuple[LiteralString, ...]] = (
    "INSERT INTO rask.maintenance_due SELECT gen_random_uuid(), '{}'::jsonb WHERE false",
    "UPDATE rask.maintenance_due SET due = due WHERE false",
    "DELETE FROM rask.maintenance_due WHERE false",
    "INSERT INTO rask.cadence_stamps SELECT gen_random_uuid(), 'd', 'p', now() WHERE false",
    "UPDATE rask.cadence_stamps SET maintained_at = maintained_at WHERE false",
    "INSERT INTO rask.maintenance_outcomes SELECT gen_random_uuid(), now(), true, NULL, NULL, 0 WHERE false",
    "UPDATE rask.maintenance_outcomes SET ok = ok WHERE false",
    "SELECT count(*) FROM rask.drift_counts",
    "INSERT INTO rask.drift_counts SELECT 'c', 0 WHERE false",
    "UPDATE rask.drift_counts SET items = items WHERE false",
    "SELECT count(*) FROM rask.maintenance_policies",
    "INSERT INTO rask.events_owed (event_id, topic, body, state) VALUES ('e', 'lineage', '{}', 'owed')",
)
#: The governance rows the catalog alone writes, records maintenance never reads, the delete of a stamp, which goes with
#: its table's row, and the delete of a drift count, which nothing deletes.
_NOT_ITS_OWN: Final[tuple[LiteralString, ...]] = (
    "DELETE FROM rask.cadence_stamps WHERE false",
    "INSERT INTO rask.maintenance_policies SELECT 'table', 'k', 'n' WHERE false",
    "UPDATE rask.maintenance_policies SET name = name WHERE false",
    "DELETE FROM rask.maintenance_policies WHERE false",
    "UPDATE rask.warehouses SET id = id WHERE false",
    "UPDATE rask.governed_objects SET protected = protected WHERE false",
    "DELETE FROM rask.governed_objects WHERE false",
    "DELETE FROM rask.maintenance_outcomes WHERE false",
    "DELETE FROM rask.drift_counts WHERE false",
    "SELECT count(*) FROM rask.contracts",
    "SELECT count(*) FROM rask.roles",
    "SELECT count(*) FROM rask.principals",
    "SELECT count(*) FROM rask.events_owed",
    "UPDATE rask.events_owed SET state = state WHERE false",
    "DELETE FROM rask.events_owed WHERE false",
    "INSERT INTO rask.events_owed (event_id, topic, body, state, settled_at) VALUES ('e', 'lineage', '{}', 'sent', now())",
)
#: The catalog reads the due list and each table's last outcome for its doors, and writes none of maintenance's tables.
_THE_CATALOG_READS: Final[tuple[LiteralString, ...]] = (
    "SELECT count(*) FROM rask.maintenance_due",
    "SELECT count(*) FROM rask.maintenance_outcomes",
)
_THE_CATALOG_DOES_NOT_WRITE: Final[tuple[LiteralString, ...]] = (
    "DELETE FROM rask.maintenance_due WHERE false",
    "UPDATE rask.maintenance_outcomes SET ok = ok WHERE false",
    "UPDATE rask.cadence_stamps SET maintained_at = maintained_at WHERE false",
    "SELECT count(*) FROM rask.cadence_stamps",
    "SELECT count(*) FROM rask.drift_counts",
)


def _answer(conninfo: str, statement: LiteralString) -> str:
    """`_ANSWERED`, or the SQLSTATE the server refused `statement` with. Nothing it does is kept."""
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
        "catalog": {statement: _answer(catalog, statement) for statement in (*_THE_CATALOG_READS, *_THE_CATALOG_DOES_NOT_WRITE)},
    }

    assert answers == {
        "maintenance": dict.fromkeys(_ITS_OWN, _ANSWERED) | dict.fromkeys(_NOT_ITS_OWN, _REFUSED),
        "catalog": dict.fromkeys(_THE_CATALOG_READS, _ANSWERED) | dict.fromkeys(_THE_CATALOG_DOES_NOT_WRITE, _REFUSED),
    }
