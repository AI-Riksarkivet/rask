"""A commit's author is recorded once, for one caller, whichever replica records it (ADR 0187, ADR 0230 §4).

Two requests recording one transaction at one version of one table, for two callers, each from a replica's pool of its
own: the row's key is the create-if-absent, so one is recorded and the other is refused as another commit's, and the row
names the one recorded. The race is staged on the database, as every race of the catalog's rows is: the test holds a
lock on the table both inserts need, waits until both of the catalog's sessions wait on it, then lets them go.
"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import psycopg
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import DATABASE_APPLICATION_NAME
from catalog.services import commit_rows, provenance
from lakehouse.database import Database
from lakehouse.records import committed_files as recorded_files
from lakehouse.storage.stored_objects import ObjectIdentity
from tests import seeding
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_credentials import IssuedCredential
from tests.postgres_fixtures import opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


def test_two_requests_recording_one_transaction_for_two_authors_admit_one(
    postgres: PostgresServer,
    catalog_database: PostgresDatabase,
    catalog_credential: IssuedCredential,
    catalog_pool: Database,
    tmp_path: Path,
) -> None:
    table, transaction = str(uuid.uuid4()), str(uuid.uuid4())
    seeding.put_table(catalog_database.url, table, name="lance_catalog$db$t", location=f"file:///estate/{table}")
    digest = commit_rows.manifest_digest(b"the staged manifest")

    def recording(database: Database, author: str) -> bool | type[Exception]:
        record = partial(commit_rows.record_author, table_uuid=table, transaction_uuid=transaction, version=2, ref="", author=author, manifest=digest)
        try:
            return database.file_blocking(record)
        except commit_rows.AuthorRecordedError as refused:
            return type(refused)

    with (
        opened_pool(postgres, catalog_database, tmp_path, catalog_credential, role=ROLES.catalog, application_name=DATABASE_APPLICATION_NAME) as replica,
        psycopg.connect(catalog_database.url) as holder,
        ThreadPoolExecutor(max_workers=2) as requests,
    ):
        holder.execute("LOCK TABLE rask.commit_authors IN SHARE MODE")
        alice = requests.submit(recording, catalog_pool, "dex~alice")
        bob = requests.submit(recording, replica.database, "dex~bob")
        until_waiting_on_a_lock(catalog_database, 2)
        holder.commit()
        answers = {"dex~alice": alice.result(timeout=30), "dex~bob": bob.result(timeout=30)}

    recorded = seeding.commit_author(catalog_database.url, table, transaction_uuid=transaction, version=2)
    assert recorded is not None
    assert sorted(answers.values(), key=str) == sorted([True, commit_rows.AuthorRecordedError], key=str)
    assert answers[recorded["author"]] is True


def test_an_author_whose_twins_row_is_forgotten_under_it_is_recorded(
    catalog_database: PostgresDatabase, catalog_pool: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry of a commit finds its twin's row refusing its insert, and the twin's failed attempt forgets that row before
    the retry reads it: the record is then the retry's to make, never refused as another commit's."""
    table, transaction = str(uuid.uuid4()), str(uuid.uuid4())
    seeding.put_table(catalog_database.url, table, name="lance_catalog$db$t", location=f"file:///estate/{table}")
    seeding.put_commit_author(catalog_database.url, table, transaction_uuid=transaction, version=2, author="dex~alice", manifest=None)
    read = commit_rows._author_row

    async def forgotten_first(session: AsyncSession, table: uuid.UUID, *, transaction: uuid.UUID, version: int) -> commit_rows.CommitAuthorRow | None:
        monkeypatch.setattr(commit_rows, "_author_row", read)
        with psycopg.connect(catalog_database.url, autocommit=True) as twin:
            twin.execute("DELETE FROM rask.commit_authors WHERE table_uuid = %s", (str(table),))
        return await read(session, table, transaction=transaction, version=version)

    monkeypatch.setattr(commit_rows, "_author_row", forgotten_first)
    record = partial(commit_rows.record_author, table_uuid=table, transaction_uuid=transaction, version=2, ref="", author="dex~alice", manifest=None)

    assert (catalog_pool.file_blocking(record), seeding.commit_author(catalog_database.url, table, transaction_uuid=transaction, version=2)) == (
        True,
        {"author": "dex~alice", "ref": "", "manifest": None},
    )


#: Past both measured limits: psycopg's 65,535 parameters (13,108 files of 5 binds) and Postgres's nesting of an expanded
#: ``(uuid, version) IN (...)`` (about 10,000 pairs).
_MANY = 20_000
#: Past the 65,535 parameters one statement binds: a single-column list bound value by value fails only here.
_MORE_THAN_A_STATEMENT_BINDS = 70_000


def test_a_commits_rows_take_any_number_of_files_and_authors_in_one_statement(catalog_database: PostgresDatabase, catalog_pool: Database) -> None:
    """A commit of many files records them all, a pass that confirms many versions forgets all their authors, and an
    erasure's walk over more derived tables than a statement binds reads where provenance saw them, each in one call: a
    list a caller sizes is one array bind."""
    table, transaction = str(uuid.uuid4()), str(uuid.uuid4())
    seeding.put_table(catalog_database.url, table, name="lance_catalog$db$t", location=f"file:///estate/{table}")
    committed = recorded_files.CommittedFiles(
        transaction_uuid=transaction,
        files=[recorded_files.CommittedFile(path=f"data/{at}.lance", identity=ObjectIdentity(etag="e", size=1)) for at in range(_MANY)],
    )
    authors = [(str(uuid.uuid4()), version) for version in range(_MANY)]
    for transaction_uuid, version in authors[:2]:
        seeding.put_commit_author(catalog_database.url, table, transaction_uuid=transaction_uuid, version=version, author="dex~alice", manifest=None)

    recorded = catalog_pool.file_blocking(partial(recorded_files.record, table_uuid=table, committed=committed))
    catalog_pool.write_blocking(partial(commit_rows.forget_authors, table_uuid=table, commits=authors))

    held = catalog_pool.read_blocking(partial(recorded_files.of_table, table_uuid=table))
    seen = catalog_pool.read_blocking(partial(provenance.seen, tables=[uuid.uuid4() for _ in range(_MORE_THAN_A_STATEMENT_BINDS)]))
    assert (recorded, [len(commit.files) for commit in held], seeding.commit_authors_of(catalog_database.url, table), seen) == (True, [_MANY], [], {})
