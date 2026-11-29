"""Maintenance's base role reads the maintenance policies in the catalog's database and nothing else (ADR 0230 §9): the
catalog's revisions grant it ``SELECT`` on ``rask.maintenance_policies`` and no other privilege, so a pod holding its
credential can neither change a policy, which may be a legal hold, nor read another governance record.

Each statement runs as maintenance's pods run theirs: logged in on a credential the store's database engine issued, acting
as the base role from the session's start (``lakehouse.database``).
"""

from typing import Final, LiteralString

import psycopg
from psycopg.conninfo import make_conninfo

from tests.database_credentials import CredentialIssuer
from tests.postgres_server import ROLES, PostgresDatabase


_ANSWERED: Final = "answered"
#: The server's SQLSTATE for a statement the session's role holds no privilege for.
_REFUSED: Final = "42501"

_READS_THE_POLICIES: Final = "SELECT count(*) FROM rask.maintenance_policies"
#: Every other privilege a base role could hold on the tables the revisions make, one statement each.
_OTHERWISE: Final[tuple[LiteralString, ...]] = (
    "INSERT INTO rask.maintenance_policies (kind, key, name, settings) VALUES ('table', 'k', 'n', '{}')",
    "UPDATE rask.maintenance_policies SET name = name",
    "DELETE FROM rask.maintenance_policies",
    "SELECT count(*) FROM rask.contracts",
    "SELECT count(*) FROM rask.roles",
    "SELECT count(*) FROM rask.principals",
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


def test_maintenance_reads_the_policies_and_nothing_else(postgres_database: PostgresDatabase, issue_credential: CredentialIssuer) -> None:
    credential = issue_credential(ROLES.maintenance)
    conninfo = make_conninfo(postgres_database.url, user=credential.username, password=credential.password, options=f"-c role={ROLES.maintenance}")

    answers = {statement: _answer(conninfo, statement) for statement in (_READS_THE_POLICIES, *_OTHERWISE)}

    assert answers == {_READS_THE_POLICIES: _ANSWERED} | dict.fromkeys(_OTHERWISE, _REFUSED)
