"""A failed tag or branch operation carries the Lance Namespace spec's code for that failure, which clients dispatch on.

pylance raises a bare `ValueError` or `OSError`, which the catalog must translate or it is answered as an internal error.
"""

from collections.abc import Callable
from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import (
    ConcurrentModificationError,
    CreateNamespaceRequest,
    CreateTableTagRequest,
    DeleteTableBranchRequest,
    DeleteTableTagRequest,
    GetTableTagVersionRequest,
    InvalidTableStateError,
    ListTableTagsRequest,
    TableBranchAlreadyExistsError,
    TableBranchNotFoundError,
    TableTagAlreadyExistsError,
    TableTagNotFoundError,
    TableVersionNotFoundError,
    UpdateTableTagRequest,
    connect,
)
from lance_namespace_urllib3_client.models.create_table_branch_request import CreateTableBranchRequest
from lance_namespace_urllib3_client.models.list_table_branches_request import ListTableBranchesRequest
from tables_by_name import open_by_name

from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.refs import create_branch, create_tag, delete_branch, delete_tag, get_tag_version, list_branches, list_tags, update_tag
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.door_tables import door_table, held_and_resolved
from tests.postgres_server import PostgresDatabase


TABLE_ID = ["db", "rows"]
SCHEMA = pa.schema([pa.field("id", pa.int64())])

#: A version far past the few the fixture commits.
MISSING_VERSION = 999_999

LIVE_TAG = "published"
LIVE_BRANCH = "staging"
ABSENT = "no-such-ref"
#: A tag no ref file can name: `<name>.json` would be 256 bytes, one past what a key segment may hold.
TOO_LONG_FOR_A_KEY_SEGMENT = "a" * 251

_Call = Callable[[object], object]


def _table(ids: list[int]) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64())}, schema=SCHEMA)


@pytest.fixture
def ns(tmp_path: Path):  # noqa: ANN201 — LanceNamespace is runtime-only
    """A namespace whose table carries one tag and one branch."""
    root = str(tmp_path / "data")
    namespace = connect("dir", {"root": root})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(namespace, StorageOptions(), TABLE_ID, table=_table([1, 2, 3]), root=root, mode="create")
    dataset = open_by_name(namespace, StorageOptions(), TABLE_ID)
    dataset.tags.create(LIVE_TAG, 1)
    dataset.create_branch(LIVE_BRANCH, None)
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database, postgres_database: PostgresDatabase) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on `ns`, with its row in the database."""
    control = ControlRoot(control_root=str(tmp_path / "control"))
    held_and_resolved(ns, catalog_pool, postgres_database.url, TABLE_ID)
    return door_table(ns, control, TABLE_ID, database=catalog_pool)


@pytest.mark.parametrize("tag", [pytest.param(ABSENT, id="absent"), pytest.param(TOO_LONG_FOR_A_KEY_SEGMENT, id="no-ref-file-can-name-it")])
@pytest.mark.parametrize(
    ("door", "call"),
    [
        ("tags/update", lambda table, tag: update_tag(table, StorageOptions(), UpdateTableTagRequest(id=TABLE_ID, tag=tag, version=1))),
        ("tags/delete", lambda table, tag: delete_tag(table, StorageOptions(), DeleteTableTagRequest(id=TABLE_ID, tag=tag))),
        ("tags/version", lambda table, tag: get_tag_version(table, StorageOptions(), GetTableTagVersionRequest(id=TABLE_ID, tag=tag))),
    ],
)
def test_a_missing_tag_mints_tag_not_found(table: DoorTable, door: str, call: Callable[[DoorTable, str], object], tag: str) -> None:
    """A tag no ref file can name is missing too, though the store refuses its key with an error that carries no code."""
    with pytest.raises(TableTagNotFoundError) as caught:
        call(table, tag)
    assert caught.value.code == 8, f"{door} minted code {caught.value.code} for a missing tag, not 8"


@pytest.mark.parametrize(
    ("door", "call"),
    [
        # The tag exists, so only the version is missing.
        ("tags/update", lambda table: update_tag(table, StorageOptions(), UpdateTableTagRequest(id=TABLE_ID, tag=LIVE_TAG, version=MISSING_VERSION))),
        ("tags/create", lambda table: create_tag(table, StorageOptions(), CreateTableTagRequest(id=TABLE_ID, tag="fresh", version=MISSING_VERSION))),
        # pylance raises `OSError` here and `ValueError` for the two above.
        (
            "branches/create",
            lambda table: create_branch(table, StorageOptions(), CreateTableBranchRequest(id=TABLE_ID, name="fresh", from_version=MISSING_VERSION)),
        ),
    ],
)
def test_a_missing_version_mints_version_not_found(table: DoorTable, door: str, call: _Call) -> None:
    """The ref a caller names is there and the version is not."""
    with pytest.raises(TableVersionNotFoundError) as caught:
        call(table)
    assert caught.value.code == 11, f"{door} minted code {caught.value.code} for a missing version, not 11"


def test_creating_a_tag_that_already_exists_mints_tag_already_exists(table: DoorTable) -> None:
    """The caller can fix this by choosing another name."""
    with pytest.raises(TableTagAlreadyExistsError) as caught:
        create_tag(table, StorageOptions(), CreateTableTagRequest(id=TABLE_ID, tag=LIVE_TAG, version=1))
    assert caught.value.code == 9, f"a tag collision minted code {caught.value.code}, not 9"


@pytest.mark.parametrize(
    ("door", "call"),
    [
        ("branches/delete", lambda table: delete_branch(table, StorageOptions(), DeleteTableBranchRequest(id=TABLE_ID, name=ABSENT))),
        # The source branch is missing. pylance reports that as a missing version, so the door reads the branch list first.
        (
            "branches/create from a missing source",
            lambda table: create_branch(table, StorageOptions(), CreateTableBranchRequest(id=TABLE_ID, name="fresh", from_branch=ABSENT, from_version=1)),
        ),
        # pylance resolves branch and version as one reference and reports a missing branch as a missing version.
        (
            "tags/create on a missing branch",
            lambda table: create_tag(table, StorageOptions(), CreateTableTagRequest(id=TABLE_ID, tag="fresh", version=1, branch=ABSENT)),
        ),
        (
            "tags/update on a missing branch",
            lambda table: update_tag(table, StorageOptions(), UpdateTableTagRequest(id=TABLE_ID, tag=LIVE_TAG, version=1, branch=ABSENT)),
        ),
    ],
)
def test_a_missing_branch_mints_branch_not_found(table: DoorTable, door: str, call: _Call) -> None:
    """The branch may be the one acted on, or the source a new branch or tag is cut from."""
    with pytest.raises(TableBranchNotFoundError) as caught:
        call(table)
    assert caught.value.code == 22, f"{door} minted code {caught.value.code} for a missing branch, not 22"


def test_a_branch_a_tag_names_is_refused_invalid_table_state_naming_the_tag(table: DoorTable) -> None:
    """Lance refuses to delete a branch a tag names, so the door asks before it deletes anything."""
    table.open_unchecked(StorageOptions()).tags.create("pin", (LIVE_BRANCH, None))

    with pytest.raises(InvalidTableStateError, match="tag 'pin'") as caught:
        delete_branch(table, StorageOptions(), DeleteTableBranchRequest(id=TABLE_ID, name=LIVE_BRANCH))

    assert caught.value.code == 19
    assert LIVE_BRANCH in table.open_unchecked(StorageOptions()).branches.list()


def test_a_branch_cut_from_main_by_name_is_created(table: DoorTable) -> None:
    """Every table has `main` and no branch list names it, so it must not be taken for a missing branch."""
    create_branch(table, StorageOptions(), CreateTableBranchRequest(id=TABLE_ID, name="fresh", from_branch="main"))

    assert table.open_unchecked(StorageOptions()).branches.list()["fresh"].get("parent_branch") is None


@pytest.mark.parametrize(
    ("listing", "names"),
    [
        pytest.param(
            lambda table, token: list_tags(table, StorageOptions(), ListTableTagsRequest(id=TABLE_ID, limit=1, page_token=token)),
            ["a", "b", LIVE_TAG],
            id="tags",
        ),
        pytest.param(
            lambda table, token: list_branches(table, StorageOptions(), ListTableBranchesRequest(id=TABLE_ID, limit=1, page_token=token)),
            ["a", "b", LIVE_BRANCH],
            id="branches",
        ),
    ],
)
def test_a_ref_listing_pages_by_its_limit(table: DoorTable, listing: Callable[[DoorTable, str | None], object], names: list[str]) -> None:
    """A caller that pages one at a time reads every ref once."""
    dataset = table.open_unchecked(StorageOptions())
    for name in ("a", "b"):
        dataset.tags.create(name, 1)
        dataset.create_branch(name, None)

    seen: list[str] = []
    token: str | None = None
    while True:
        page = listing(table, token)
        refs = getattr(page, "tags", None) or getattr(page, "branches", None) or {}
        assert len(refs) <= 1, refs
        seen.extend(refs)
        token = getattr(page, "page_token", None)
        if not token:
            break

    assert seen == names


def test_a_version_error_names_the_source_branch_not_the_one_being_created(table: DoorTable) -> None:
    """The version is missing from the source's history, and the new branch does not exist yet."""
    with pytest.raises(TableVersionNotFoundError) as caught:
        create_branch(table, StorageOptions(), CreateTableBranchRequest(id=TABLE_ID, name="fresh", from_branch=LIVE_BRANCH, from_version=MISSING_VERSION))
    assert LIVE_BRANCH in str(caught.value), f"the version error named the wrong branch: {caught.value}"


@pytest.mark.parametrize("name", [pytest.param(LIVE_BRANCH, id="listed"), pytest.param("main", id="main-which-no-list-names")])
def test_creating_a_branch_that_already_exists_mints_branch_already_exists(table: DoorTable, name: str) -> None:
    """pylance answers a listed name with an internal error, and `main` as a malformed name."""
    with pytest.raises(TableBranchAlreadyExistsError) as caught:
        create_branch(table, StorageOptions(), CreateTableBranchRequest(id=TABLE_ID, name=name))
    assert caught.value.code == 23, f"a branch collision minted code {caught.value.code}, not 23"


@pytest.mark.parametrize(
    ("door", "call"),
    [
        ("tags/create", lambda table: create_tag(table, StorageOptions(), CreateTableTagRequest(id=TABLE_ID, tag="fresh", version=1))),
        ("tags/update", lambda table: update_tag(table, StorageOptions(), UpdateTableTagRequest(id=TABLE_ID, tag=LIVE_TAG, version=1))),
        ("branches/create", lambda table: create_branch(table, StorageOptions(), CreateTableBranchRequest(id=TABLE_ID, name="fresh"))),
    ],
)
def test_a_ref_write_while_a_reclaim_holds_the_tables_history_mints_concurrent_modification(
    table: DoorTable, postgres_database: PostgresDatabase, door: str, call: _Call
) -> None:
    """Lance's reclaim reads the refs once, so a ref written while it runs could name a version it then deletes."""
    dataset = table.open_unchecked(StorageOptions())
    refs = (dataset.tags.list(), dataset.branches.list())
    seeding.put_history_hold(postgres_database.url, table.resolved.require_uuid(), work="reclaim")

    with pytest.raises(ConcurrentModificationError) as caught:
        call(table)

    assert caught.value.code == 14, f"{door} minted code {caught.value.code} while a reclaim held the history, not 14"
    reopened = table.open_unchecked(StorageOptions())
    assert (reopened.tags.list(), reopened.branches.list()) == refs, f"{door} wrote a ref while a reclaim held the history"
