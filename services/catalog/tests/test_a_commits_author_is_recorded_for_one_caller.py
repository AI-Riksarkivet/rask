"""A commit's author is recorded once, for one caller, whichever replica records it.

The race is staged on the database: the test holds a lock both inserts need until both sessions wait on it.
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
    """A retry's insert is refused by its twin's row, and the twin's failed attempt forgets that row before the retry reads it:
    the retry records the author and is not refused as another commit's."""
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


#: Above psycopg's 65,535 parameters, which 13,108 files of 5 reach, and above the about 10,000 pairs at which Postgres
#: refuses an expanded `(uuid, version) IN (...)` as nested too deep.
_MANY = 20_000
#: Past the 65,535 parameters one statement binds: a single-column list bound value by value fails only here.
_MORE_THAN_A_STATEMENT_BINDS = 70_000


def test_a_commits_rows_take_any_number_of_files_and_authors_in_one_statement(catalog_database: PostgresDatabase, catalog_pool: Database) -> None:
    """A commit's files, the authors a pass forgets and the derived tables an erasure walks are each bound as one array, so
    their number meets no limit of a statement."""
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
