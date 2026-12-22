"""A maintenance pass over tables on a real object store, then the scan for orphaned files over what the passes left.

An object store has no directories, and its paths are `bucket/key`, so the scan's rules can fail here where they hold on a
local disk. A pass removes old versions, so the module only ever touches buckets of its own.
"""

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import lance
import pyarrow as pa
import pyarrow.fs as pafs
import pytest
from lance import blob_array, blob_field
from lance_namespace import connect
from lance_namespace_urllib3_client.models import CreateNamespaceRequest, RegisterTableRequest
from liveness import skip_unless_live
from pydantic import BaseModel, Field
from throwaway_rustfs import ThrowawayStore

from catalog.services.warehouses import ensure_catalog_row
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import normalise
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.options import s3_filesystem
from maintenance.core.config import DATABASE_APPLICATION_NAME, MaintenanceSettings
from maintenance.services import orphans
from maintenance.services.orphans import OrphanFile
from maintenance.services.table_pass import PassOutcome, TableTask, run_table_pass
from tests import database_credentials, seeding
from tests.postgres_fixtures import opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


pytestmark = [pytest.mark.e2e, pytest.mark.rustfs_provisioning]

#: A stray data file the module plants. Without it, a scan that reported nothing at all would pass every test that a file is
#: not reported.
STRAY_IN_PASSED = "data/00000000000000000000000000deadbeef.lance"


class Estate(BaseModel):
    """The module's three buckets and the five tables written across them."""

    ctl: str
    reg: str
    deact: str
    plain_uri: str
    blob_uri: str
    branch_uri: str
    reg_uri: str
    deact_uri: str
    #: The uuid of each table that gets a pass, by its location.
    uuids: dict[str, str] = Field(default_factory=dict)


def _rows(n: int = 3, offset: int = 0) -> pa.Table:
    return pa.table({"id": pa.array(range(offset, offset + n), pa.int64()), "v": pa.array([f"r{i}" for i in range(n)])})


def _wipe(client: Any, bucket: str) -> None:
    """Delete `bucket` and every object in it. A failure is printed and fails no test."""
    try:
        pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket)
        for page in pages:
            keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
            if keys:
                client.delete_objects(Bucket=bucket, Delete={"Objects": keys})
        client.delete_bucket(Bucket=bucket)
    except Exception as exc:  # noqa: BLE001 — a leaked test bucket is untidy; a failed teardown is misleading
        print(f"teardown: could not remove {bucket}: {exc}")  # noqa: T201


@pytest.fixture(scope="module")
def s3(rustfs_store: ThrowawayStore) -> Any:
    """A client on the throwaway store, signed with its root key pair."""
    from pydantic import SecretStr

    from lakehouse.storage.client import s3_client
    from lakehouse.storage.credential import S3KeyPair

    client = s3_client(
        rustfs_store.endpoint, key_pair=S3KeyPair(access_key_id=rustfs_store.root_access_key, secret_access_key=SecretStr(rustfs_store.root_secret()))
    )
    skip_unless_live(rustfs_store.endpoint, what="the S3 store", probe=lambda _url, _timeout: client.list_buckets())
    return client


@pytest.fixture(scope="module")
def module_database(postgres: PostgresServer) -> Iterator[PostgresDatabase]:
    """A catalog database holding no maintenance policy, so every pass runs under the defaults."""
    database = postgres.create_database()
    yield database
    postgres.drop_database(database)


@pytest.fixture(scope="module")
def estate(s3: Any, rustfs_store: ThrowawayStore, module_database: PostgresDatabase) -> Iterator[Estate]:
    """Three fresh buckets holding five Lance tables, and the rows of an active and a deactivated warehouse."""
    tag = uuid.uuid4().hex[:8]
    names = {k: f"rask-e2e-maint-{tag}-{k}" for k in ("ctl", "reg", "deact")}
    try:
        for bucket in names.values():
            s3.create_bucket(Bucket=bucket)
    except Exception as exc:  # noqa: BLE001 — a scoped/vended credential cannot create buckets
        for bucket in names.values():
            _wipe(s3, bucket)
        pytest.skip(f"the credential at {rustfs_store.endpoint} may not create buckets, which this suite requires: {exc}")

    built = Estate(
        ctl=names["ctl"],
        reg=names["reg"],
        deact=names["deact"],
        plain_uri=f"s3://{names['ctl']}/plain",
        blob_uri=f"s3://{names['ctl']}/blobtbl",
        branch_uri=f"s3://{names['ctl']}/branched",
        reg_uri=f"s3://{names['reg']}/regtbl",
        deact_uri=f"s3://{names['deact']}/deacttbl",
    )
    pinned = _settings_for(built, rustfs_store)
    options = pinned.storage_options()

    # Three writes make three fragments, which Lance's planner lists for compaction. It has nothing to list for one.
    lance.write_dataset(_rows(), built.plain_uri, storage_options=options.in_clear())
    lance.write_dataset(_rows(offset=10), built.plain_uri, mode="append", storage_options=options.in_clear())
    lance.write_dataset(_rows(offset=20), built.plain_uri, mode="append", storage_options=options.in_clear())
    lance.dataset(built.plain_uri, storage_options=options.in_clear()).tags.create("blessed", 1)

    # Payloads of 120 kB are large enough that Lance writes them to `data/<data file's stem>/*.blob`, files that
    # `data_files()` does not name.
    schema = pa.schema([pa.field("id", pa.int64()), blob_field("payload")])
    lance.write_dataset(
        pa.table({"id": [1, 2], "payload": blob_array([b"x" * 120_000, b"y" * 120_000])}, schema=schema),
        built.blob_uri,
        mode="overwrite",
        data_storage_version="2.2",
        storage_options=options.in_clear(),
    )

    # A branch's files lie under `tree/feature-a/`, and main's manifest names none of them.
    branch = lance.write_dataset(_rows(), built.branch_uri, storage_options=options.in_clear()).create_branch("feature-a")
    lance.write_dataset(_rows(2), branch, mode="append", storage_options=options.in_clear())

    for uri in (built.reg_uri, built.deact_uri):
        lance.write_dataset(_rows(), uri, storage_options=options.in_clear())

    # Maintenance passes only a table the catalog names, so each is registered as the catalog does it: in its bucket's
    # `__manifest`, under a namespace that has a uuid, and as a row of the catalog's database with its location.
    placed = ((built.ctl, built.plain_uri, pinned.estate_warehouse), (built.reg, built.reg_uri, "wh-reg"), (built.deact, built.deact_uri, "wh-deact"))
    for bucket, uri, warehouse in placed:
        name = uri.rsplit("/", 1)[-1]
        namespace = connect("dir", {"root": f"s3://{bucket}", **{f"storage.{key}": value for key, value in options.in_clear().items()}})
        ensure_catalog_row(namespace, warehouse)
        namespace.create_namespace(CreateNamespaceRequest(id=[warehouse, "e2e"], properties={UUID_PROPERTY: str(uuid.uuid4())}))
        namespace.register_table(RegisterTableRequest(id=[warehouse, "e2e", name], location=name))
        built.uuids[uri] = str(uuid.uuid4())
        seeding.put_table(module_database.url, built.uuids[uri], name=f"{warehouse}$e2e${name}", location=normalise(uri), laid_out=False)

    # A pass finds a table's warehouse by the first segment of the table's name.
    for wid, bucket, status in (("wh-reg", built.reg, "active"), ("wh-deact", built.deact, "deactivated")):
        seeding.put_warehouse(module_database.url, {"id": wid, "project": "e2e-maint", "bucket": bucket, "status": status})

    yield built

    for bucket in names.values():
        _wipe(s3, bucket)


def _settings_for(estate: Estate, store: ThrowawayStore) -> MaintenanceSettings:
    """Maintenance's settings on this module's buckets.

    `get_settings()` would read the environment, and could send a pass to a bucket the module did not make.
    """
    return MaintenanceSettings(
        s3_endpoint=store.endpoint,
        s3_access_key_id=store.root_access_key,
        s3_secret_access_key=store.root_secret(),
        s3_bucket=estate.ctl,
        s3_region="us-east-1",
        older_than_days=1,
    )


@pytest.fixture(scope="module")
def settings(estate: Estate, rustfs_store: ThrowawayStore) -> MaintenanceSettings:
    return _settings_for(estate, rustfs_store)


@pytest.fixture(scope="module")
def maintenance_pool(postgres: PostgresServer, module_database: PostgresDatabase, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Database]:
    """Maintenance's own connections to the module's database."""
    credential = database_credentials.issue(module_database.issuer_url, base=ROLES.maintenance)
    try:
        with opened_pool(
            postgres,
            module_database,
            tmp_path_factory.mktemp("maintenance-credential"),
            credential,
            role=ROLES.maintenance,
            application_name=DATABASE_APPLICATION_NAME,
        ) as opened:
            yield opened.database
    finally:
        database_credentials.revoke(module_database.issuer_url, credential)


@pytest.fixture(scope="module")
def passed(estate: Estate, settings: MaintenanceSettings, maintenance_pool: Database) -> dict[str, PassOutcome]:
    """The outcome of one pass over each registered table, by its location."""
    return {uri: run_table_pass(TableTask(uuid=table_uuid, location=uri), settings, database=maintenance_pool) for uri, table_uuid in estate.uuids.items()}


@pytest.fixture(scope="module")
def scanned(estate: Estate, settings: MaintenanceSettings, s3: Any, passed: dict[str, PassOutcome]) -> list[OrphanFile]:
    """Every orphan the scan names in the plain and the blob table, once both have had their pass.

    A stray data file and a `.lance-reserved` marker are planted in the plain table first. Lance writes no such marker for
    these tables itself.
    """
    assert passed, "the passes must have run before the scan"
    s3.put_object(Bucket=estate.ctl, Key=f"plain/{STRAY_IN_PASSED}", Body=b"a fragment no manifest references")
    s3.put_object(Bucket=estate.ctl, Key="plain/.lance-reserved", Body=b"")
    # The scan leaves out a file that may still be being written, and the store gives times in whole seconds, so the scan
    # must start in a later second than the planting.
    planted = float(int(time.time()))
    deadline = time.monotonic() + 5
    while time.time() < planted + 1.05:
        assert time.monotonic() < deadline, "the clock did not move"
    fs = s3_filesystem(settings.storage_options())
    found: list[OrphanFile] = []
    for uri in (estate.plain_uri, estate.blob_uri):
        scan = orphans.scan_dataset(fs, uri, prefix=uri.removeprefix("s3://"), storage_options=settings.storage_options())
        assert scan.checked, f"{uri} was not scanned: {scan.reason}"
        found.extend(scan.orphans)
    return found


def test_a_pass_lists_the_compaction_it_does_not_run_on_object_storage(
    estate: Estate, settings: MaintenanceSettings, passed: dict[str, PassOutcome], module_database: PostgresDatabase
) -> None:
    """A table of three small fragments is recorded as due for compaction and keeps its three fragments.

    The record shows that the pass did its work. Versions removed would not, since none is a day old yet.
    """
    (plain,) = passed[estate.plain_uri].results
    record = seeding.read_due(module_database.url, estate.uuids[estate.plain_uri])
    assert (plain.error, plain.due) == (None, "due"), f"three appends should have been listed for compaction, got {plain.model_dump()}"
    assert record is not None and record.compaction is not None and record.compaction.fragments == 3, record
    assert len(lance.dataset(estate.plain_uri, storage_options=settings.storage_options().in_clear()).get_fragments()) == 3, "the pass rewrote the table"


def test_a_registry_only_buckets_table_is_passed_and_a_deactivated_ones_is_not(
    estate: Estate, settings: MaintenanceSettings, passed: dict[str, PassOutcome]
) -> None:
    """Maintenance finds a warehouse's bucket by the warehouse's row alone, and deletes nothing in a deactivated one.

    The time of the next pass shows why the deactivated one was left alone: a pass that could not read the row would be
    tried again within minutes.
    """
    deactivated = passed[estate.deact_uri]
    assert [result.uri for result in passed[estate.reg_uri].results] == [estate.reg_uri], "a bucket known only to the warehouse registry went unmaintained"
    assert deactivated.results == [], "a DEACTIVATED warehouse's table was maintained"
    assert deactivated.next_due is not None and deactivated.next_due - datetime.now(UTC) > timedelta(hours=settings.recheck_hours - 1), (
        f"a deactivated warehouse's table is passed again at {deactivated.next_due}, not at its recheck"
    )


def test_a_stray_data_file_on_s3_is_still_reported(estate: Estate, scanned: list[OrphanFile]) -> None:
    """A data file that no manifest names is an orphan of the kind `data`."""
    found = {(o.dataset, o.path, o.kind) for o in scanned}
    assert (estate.plain_uri, STRAY_IN_PASSED, "data") in found, f"the planted orphan was not reported: {sorted(found)}"


def test_a_real_blob_sidecar_written_by_lance_is_not_an_orphan(estate: Estate, settings: MaintenanceSettings, scanned: list[OrphanFile]) -> None:
    """A `.blob` file holds a live row's bytes, though no manifest names it.

    The test finds the files under the stem of the table's data file, so it fails if Lance starts to lay them out another
    way.
    """
    referenced, _versions = orphans.referenced_paths_of(orphans.open_dataset(estate.blob_uri, settings.storage_options()), estate.blob_uri)
    stems = [p.removeprefix("data/").removesuffix(".lance") for p in referenced if p.endswith(".lance")]
    assert stems, "the blob fixture must have at least one referenced data file"

    fs = s3_filesystem(settings.storage_options())
    sidecars = [
        info.path
        for info in fs.get_file_info(pafs.FileSelector(f"{estate.ctl}/blobtbl/data/{stems[0]}", allow_not_found=True, recursive=True))
        if info.path.endswith(".blob")
    ]
    assert sidecars, "the fixture must really have produced a `.blob` sidecar on S3 — otherwise this test asserts nothing"

    named = {(o.dataset, o.path) for o in scanned}
    for path in sidecars:
        relative = path.removeprefix(f"{estate.ctl}/blobtbl/")
        assert (estate.blob_uri, relative) not in named, f"a LIVE blob sidecar Lance wrote was named an orphan: {relative}"
    assert not any(o.path.endswith(".blob") for o in scanned), "some `.blob` was reported across the estate"


def test_a_tag_is_not_reported_as_an_orphan_on_s3(estate: Estate, settings: MaintenanceSettings, scanned: list[OrphanFile]) -> None:
    """A tag's file keeps its version from being cleaned up, so deleting the file would let the version's data go."""
    fs = s3_filesystem(settings.storage_options())
    tags = fs.get_file_info(pafs.FileSelector(f"{estate.ctl}/plain/_refs", allow_not_found=True, recursive=True))
    assert [t.path for t in tags if t.path.endswith(".json")], "the fixture must really have written a tag file on S3"
    assert not any(o.path.startswith("_refs/") for o in scanned), f"a ref was reported as an orphan: {[o.path for o in scanned if o.path.startswith('_refs/')]}"


def test_the_version_index_and_reserved_marker_are_not_reported(estate: Estate, settings: MaintenanceSettings, scanned: list[OrphanFile]) -> None:
    """No manifest names another manifest or the `.lance-reserved` marker, and neither is an orphan."""
    fs = s3_filesystem(settings.storage_options())
    listed = {info.path for info in fs.get_file_info(pafs.FileSelector(f"{estate.ctl}/plain", allow_not_found=True, recursive=True))}
    assert any(p.endswith(".manifest") for p in listed), "the fixture must really have manifests on S3"
    assert f"{estate.ctl}/plain/.lance-reserved" in listed, "the reserved marker was not planted — this test would assert nothing"

    named = [o.path for o in scanned if o.path.startswith("_versions/") or o.path == ".lance-reserved"]
    assert named == [], f"the version index / reserved marker was reported: {named}"


def test_a_branch_is_refused_on_object_storage(estate: Estate, settings: MaintenanceSettings) -> None:
    """A table with a branch is not scanned, since the scan would report the branch's own files as orphans.

    The scan knows such a table by its `tree` directory. An object store has none, so the refusal rests on the store
    answering for the shared key prefix as if it were one.
    """
    result = orphans.scan_dataset(
        s3_filesystem(settings.storage_options()),
        estate.branch_uri,
        prefix=f"{estate.ctl}/branched",
        storage_options=settings.storage_options(),
    )
    assert result.checked is False, "a branched dataset was SCANNED on S3 — the tree/ gate did not fire"
    assert result.orphans == []
    assert "tree/" in (result.reason or "")
    # Left out for good: no later try could scan it.
    assert result.excluded is True
