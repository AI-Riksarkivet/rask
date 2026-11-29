"""#80 — a table's maintenance pass and the orphan scan of a table's dataset, against REAL object storage.

Every orphan assertion in the estate was written against ``pafs.LocalFileSystem`` (tests/unit/
test_orphan_files.py). That is the right place to pin the RULES, and it cannot pin the STORE: the
three things this pass depends on are all things a local filesystem gets right for free and an object
store does differently.

1. **Directories are synthetic.** ``_unscannable_reason`` refuses a branched dataset by asking
   ``get_file_info(f"{prefix}/tree").type == Directory``. On S3 there is no such thing as a
   directory — ``tree/`` exists only as a shared key prefix, and whether the store SYNTHESISES a
   ``Directory`` FileInfo for it is a property of the store, not of Lance. If it answers ``NotFound``
   the branch gate silently opens and every file of every branch is reported as garbage.
2. **Paths are ``bucket/key``, not filesystem paths.** ``scan_dataset`` derives its relative path with
   ``posixpath.relpath(info.path, prefix)`` where ``prefix`` is ``bucket/table`` — a shape the local
   tests never produce, and the shape every refusal comparison (``rel == ".lance-reserved"``,
   ``rel.startswith("_refs/")``, the sidecar prefix test) is applied to.
3. **The blob sidecar is a real Lance write, not a fabricated directory.** The local test MAKES the
   ``data/<stem>/*.blob`` tree by hand. Here Lance writes it, from a ``blob_field``/``blob_array``
   column at ``data_storage_version="2.2"`` — so the sidecar under test is the layout Lance actually
   produces on S3, which is what the 2026-08-04 live run got wrong (29 MB of real page images named
   reclaimable).

And the pass half: #81 taught maintenance to govern a warehouse bucket the REGISTRY names beside its configured ones,
while a DEACTIVATED warehouse's is not passed (`table_pass.governs`). The registry is the warehouses' rows in the
catalog's database, here a database of this module's own.

The passes run first and the scan over what they left, as a table's orphan check scans a table its passes have
maintained.
A pass compacts nothing (ADR 0155): it expires versions and writes a due record for a table its `__manifest` names and
Lance's planner has work for, so each passed table is registered in a real `dir` namespace on its bucket, its location
claimed as a catalog door claims one, and the plain table's record is read back from object storage.

**Self-contained and destructive-by-nature.** A pass reclaims versions of the table it names and writes records on the
control root, so this suite never points at an existing bucket: it creates four uuid-suffixed buckets of its own,
passes only its own tables, and deletes them. ``LANCE_E2E_S3_BUCKET`` is deliberately NOT read —
that variable names the shared catalog bucket the CAS suite uses.

**Scope, stated plainly.** The warehouse rows are written directly to the module's database rather than through
``POST /management/v1/warehouses``. That contradicts seed_estate.py's "drive the real doors" rule and is a deliberate
bound: what is under test is the READER (``warehouse_records.get_warehouse``, the row a pass reads by its table's first
segment), not catalog provisioning — which ``test_warehouses_e2e.py`` already drives, and which would re-gate this
suite behind a deployed catalog and two tokens. This suite proves nothing about warehouse creation.

It makes and removes buckets of its own, which no identity on the shared estate may ([[XC-081]]), so it runs on the
throwaway RustFS `dagger call rustfs-provisioning` binds (`rustfs_store`), signed with that store's own root pair.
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
from lakehouse.records import location_claims
from lakehouse.storage.options import s3_filesystem
from maintenance.core.config import DATABASE_APPLICATION_NAME, MaintenanceSettings
from maintenance.services import orphans
from maintenance.services.orphans import OrphanFile
from maintenance.services.table_pass import PassOutcome, TableTask, run_table_pass
from tests import database_credentials, seeding
from tests.postgres_fixtures import opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


pytestmark = [pytest.mark.e2e, pytest.mark.rustfs_provisioning]

#: Stray `data/*.lance` files planted by hand — the POSITIVE controls. Without them every "is not
#: reported" assertion below would also pass on a scan that reports nothing at all.
STRAY_IN_PASSED = "data/00000000000000000000000000deadbeef.lance"


class Estate(BaseModel):
    """The four throwaway buckets, the six dataset URIs written across them, and the uuid of each table a pass is given."""

    ctl: str
    extra: str
    reg: str
    deact: str
    plain_uri: str
    blob_uri: str
    branch_uri: str
    extra_uri: str
    reg_uri: str
    deact_uri: str
    #: The table's uuid each passed table's claim records, by its location.
    uuids: dict[str, str] = Field(default_factory=dict)


def _rows(n: int = 3, offset: int = 0) -> pa.Table:
    return pa.table({"id": pa.array(range(offset, offset + n), pa.int64()), "v": pa.array([f"r{i}" for i in range(n)])})


def _wipe(client: Any, bucket: str) -> None:
    """Delete every object in ``bucket`` then the bucket itself. Best-effort — teardown must not red a run."""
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
    """A client on the throwaway store, via lakehouse.storage — never raw boto3 (repo rule)."""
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
    """A catalog database of this module's own: the warehouses' rows, and no policy, so every table here is passed under
    maintenance's defaults, as on an estate where none is set."""
    database = postgres.create_database()
    yield database
    postgres.drop_database(database)


@pytest.fixture(scope="module")
def estate(s3: Any, rustfs_store: ThrowawayStore, module_database: PostgresDatabase) -> Iterator[Estate]:
    """Four fresh buckets carrying six real Lance datasets, plus two warehouses' rows.

    Bucket names are lowercase/hyphen/uuid — the S3 legal set, which excludes the ``$`` and ``_`` a
    catalog table id carries, so nothing here may be derived from one.
    """
    tag = uuid.uuid4().hex[:8]
    names = {k: f"rask-e2e-maint-{tag}-{k}" for k in ("ctl", "extra", "reg", "deact")}
    try:
        for bucket in names.values():
            s3.create_bucket(Bucket=bucket)
    except Exception as exc:  # noqa: BLE001 — a scoped/vended credential cannot create buckets
        for bucket in names.values():
            _wipe(s3, bucket)
        pytest.skip(f"the credential at {rustfs_store.endpoint} may not create buckets, which this suite requires: {exc}")

    built = Estate(
        ctl=names["ctl"],
        extra=names["extra"],
        reg=names["reg"],
        deact=names["deact"],
        plain_uri=f"s3://{names['ctl']}/plain",
        blob_uri=f"s3://{names['ctl']}/blobtbl",
        branch_uri=f"s3://{names['ctl']}/branched",
        extra_uri=f"s3://{names['extra']}/extratbl",
        reg_uri=f"s3://{names['reg']}/regtbl",
        deact_uri=f"s3://{names['deact']}/deacttbl",
    )
    pinned = _settings_for(built, rustfs_store)
    options = pinned.storage_options()

    # THREE separate appends, so Lance's compaction planner has real work to list on object storage; a single-fragment
    # dataset would make the due evaluation a no-op and every assertion below vacuous. The namespace and the table carry
    # the uuids a catalog door mints (ADR 0173), registered below: the namespace's in its `__manifest` row, the table's in
    # its location's claim, since maintenance refuses a table whose policy owners it cannot identify ([[LH-523]]).
    lance.write_dataset(_rows(), built.plain_uri, storage_options=options.in_clear())
    lance.write_dataset(_rows(offset=10), built.plain_uri, mode="append", storage_options=options.in_clear())
    lance.write_dataset(_rows(offset=20), built.plain_uri, mode="append", storage_options=options.in_clear())
    # A TAG — `_refs/tags/blessed.json`, a live version pointer. The first live run of this pass named
    # every tag in the estate as an orphan.
    lance.dataset(built.plain_uri, storage_options=options.in_clear()).tags.create("blessed", 1)

    # A REAL blob sidecar: blob-v2 at data_storage_version 2.2 writes the bytes to
    # `data/<data-file-stem>/*.blob`, which `data_files()` does not name. Payloads are ~120 KB — big
    # enough that Lance sidecars them, small enough that the suite stays fast.
    schema = pa.schema([pa.field("id", pa.int64()), blob_field("payload")])
    lance.write_dataset(
        pa.table({"id": [1, 2], "payload": blob_array([b"x" * 120_000, b"y" * 120_000])}, schema=schema),
        built.blob_uri,
        mode="overwrite",
        data_storage_version="2.2",
        storage_options=options.in_clear(),
    )

    # A BRANCH — a whole parallel dataset under `tree/feature-a/`, invisible to the main branch's manifest.
    branch = lance.write_dataset(_rows(), built.branch_uri, storage_options=options.in_clear()).create_branch("feature-a")
    lance.write_dataset(_rows(2), branch, mode="append", storage_options=options.in_clear())

    for uri in (built.extra_uri, built.reg_uri, built.deact_uri):
        lance.write_dataset(_rows(), uri, storage_options=options.in_clear())

    # Each table a pass is given is one the catalog names: a row in its own bucket's `__manifest`, under a namespace carrying
    # its uuid, and its location's claim on the control root recording the table's. Every name begins with its warehouse
    # ([[LH-593]]): the control bucket's are the estate's own warehouse's, and each registered bucket's are its warehouse's,
    # each root holding its warehouse's row as the catalog gives it one.
    claims = location_claims.ClaimStore(control_root=f"s3://{built.ctl}", storage_options=options)
    placed = ((built.ctl, built.plain_uri, pinned.estate_warehouse), (built.reg, built.reg_uri, "wh-reg"), (built.deact, built.deact_uri, "wh-deact"))
    for bucket, uri, warehouse in placed:
        name = uri.rsplit("/", 1)[-1]
        namespace = connect("dir", {"root": f"s3://{bucket}", **{f"storage.{key}": value for key, value in options.in_clear().items()}})
        ensure_catalog_row(namespace, warehouse)
        namespace.create_namespace(CreateNamespaceRequest(id=[warehouse, "e2e"], properties={UUID_PROPERTY: str(uuid.uuid4())}))
        namespace.register_table(RegisterTableRequest(id=[warehouse, "e2e", name], location=name))
        built.uuids[uri] = str(uuid.uuid4())
        location_claims.take(
            claims, normalise(uri), f"{warehouse}$e2e${name}", segments=[warehouse, "e2e", name], is_gone=lambda _claim: False, uuid=built.uuids[uri]
        )

    # The warehouse REGISTRY, as the catalog's rows hold it, which a pass reads by a table's first segment
    # (`warehouse_records.get_warehouse`). `reg` is active, `deact` quarantined.
    for wid, bucket, status in (("wh-reg", built.reg, "active"), ("wh-deact", built.deact, "deactivated")):
        seeding.put_warehouse(module_database.url, {"id": wid, "project": "e2e-maint", "bucket": bucket, "status": status})

    yield built

    for bucket in names.values():
        _wipe(s3, bucket)


def _settings_for(estate: Estate, store: ThrowawayStore) -> MaintenanceSettings:
    """Settings pinned to THIS estate. Never `get_settings()` — that is lru_cached off the ambient env,
    and the one thing this suite must never do is maintain a bucket it did not create."""
    return MaintenanceSettings(
        s3_endpoint=store.endpoint,
        s3_access_key_id=store.root_access_key,
        s3_secret_access_key=store.root_secret(),
        s3_bucket=estate.ctl,
        s3_extra_buckets=estate.extra,
        s3_region="us-east-1",
        older_than_days=1,
    )


@pytest.fixture(scope="module")
def settings(estate: Estate, rustfs_store: ThrowawayStore) -> MaintenanceSettings:
    return _settings_for(estate, rustfs_store)


@pytest.fixture(scope="module")
def maintenance_pool(postgres: PostgresServer, module_database: PostgresDatabase, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Database]:
    """Maintenance's pool on the module's database, on a credential of maintenance's own."""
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
    """ONE real pass of each table the estate registers, by its location. Module-scoped: a pass reclaims versions and
    writes due records, so running them per test would both cost minutes and mean each test saw a different estate."""
    return {uri: run_table_pass(TableTask(uuid=table_uuid, location=uri), settings, database=maintenance_pool) for uri, table_uuid in estate.uuids.items()}


@pytest.fixture(scope="module")
def scanned(estate: Estate, settings: MaintenanceSettings, s3: Any, passed: dict[str, PassOutcome]) -> list[OrphanFile]:
    """Every orphan the scan names in the plain and the blob tables, run AFTER the passes (the `passed` dependency
    guarantees it) over datasets they have just maintained.

    A stray `data/*.lance` file is planted first under the passed dataset. It is the positive control — a scan that
    reports nothing would satisfy every refusal assertion in this file, and it is what makes that impossible.

    `.lance-reserved` is planted too, and unlike the tag and the blob sidecar it is NOT something
    Lance wrote here: pylance 9 does not lay one down for these datasets. Stated plainly rather than
    left implied, because an assertion about a file that does not exist is an assertion about
    nothing. What it does buy is real — the exclusion is an EXACT-match comparison
    (`rel == ".lance-reserved"`) against a path `posixpath.relpath` derived from `bucket/key`, and
    that arithmetic is the thing a LocalFileSystem test cannot reach.
    """
    assert passed, "the passes must have run before the scan"
    s3.put_object(Bucket=estate.ctl, Key=f"plain/{STRAY_IN_PASSED}", Body=b"a fragment no manifest references")
    s3.put_object(Bucket=estate.ctl, Key="plain/.lance-reserved", Body=b"")
    # The scan names a file only when the store places it surely before the scan began, and the store lists whole
    # seconds: the clock leaves the planted second first, or the positive control is cut as a file still being written.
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


# --------------------------------------------------------------------------- #
# A table's pass, on real object storage
# --------------------------------------------------------------------------- #


def test_a_pass_lists_the_compaction_it_does_not_run_on_object_storage(estate: Estate, settings: MaintenanceSettings, passed: dict[str, PassOutcome]) -> None:
    """The anti-vacuous control. Without it every other assertion here passes on a pass that opened the table and did
    nothing — which is precisely what a silently mis-credentialled or mis-pathed pass looks like from the outside.

    The due record, not `old_versions_removed`: `older_than_days` is `ge=1`, so no version of a dataset written
    seconds ago is ever eligible for reclamation. Its fragments are unchanged: maintenance rewrites nothing.
    """
    (plain,) = passed[estate.plain_uri].results
    record = seeding.read_due(settings.resolved_control_root, settings.storage_options(), estate.uuids[estate.plain_uri])
    assert (plain.error, plain.due) == (None, "due"), f"three appends should have been listed for compaction, got {plain.model_dump()}"
    assert record is not None and record.compaction is not None and record.compaction.fragments == 3, record
    assert len(lance.dataset(estate.plain_uri, storage_options=settings.storage_options().in_clear()).get_fragments()) == 3, "the pass rewrote the table"


def test_a_registry_only_buckets_table_is_passed_and_a_deactivated_ones_is_not(
    estate: Estate, settings: MaintenanceSettings, passed: dict[str, PassOutcome]
) -> None:
    """#81's residual, closed against real storage.

    `reg` is named by NO config — only by a warehouse record the pass reads at runtime, by its table's first segment,
    which is the whole point: a bucket is created by an API call, so a config-time list goes stale by construction.
    `deact` is named by a record too, and must be left alone until its recheck: deactivate is offboarding step one, and
    reclaiming a quarantined tenant's versions would leave maintenance as the one process still deleting data the estate
    has said nobody may touch. A pass that could not read the registry would be retried within minutes instead, so the
    next pass's time tells the two apart.
    """
    deactivated = passed[estate.deact_uri]
    assert [result.uri for result in passed[estate.reg_uri].results] == [estate.reg_uri], "a bucket known only to the warehouse registry went unmaintained"
    assert deactivated.results == [], "a DEACTIVATED warehouse's table was maintained"
    assert deactivated.next_due is not None and deactivated.next_due - datetime.now(UTC) > timedelta(hours=settings.recheck_hours - 1), (
        f"a deactivated warehouse's table is passed again at {deactivated.next_due}, not at its recheck"
    )


# --------------------------------------------------------------------------- #
# The orphan scan — the refusal classes, on real S3 semantics for the first time
# --------------------------------------------------------------------------- #


def test_a_stray_data_file_on_s3_is_still_reported(estate: Estate, scanned: list[OrphanFile]) -> None:
    """The positive control: a `data/*.lance` under a live dataset's prefix that no manifest names IS
    an orphan, and is classified as `data` — the kind whose reclamation loses rows, so the kind a
    reader must never learn to ignore."""
    found = {(o.dataset, o.path, o.kind) for o in scanned}
    assert (estate.plain_uri, STRAY_IN_PASSED, "data") in found, f"the planted orphan was not reported: {sorted(found)}"


def test_a_real_blob_sidecar_written_by_lance_is_not_an_orphan(estate: Estate, settings: MaintenanceSettings, scanned: list[OrphanFile]) -> None:
    """The refusal that cost 29 MB of real page images on the first live run — now against bytes Lance
    itself wrote on S3, not a directory a test fabricated.

    The sidecar path is DERIVED from the referenced set rather than hardcoded: the stem is a Lance
    implementation detail, and a test that hardcoded it would keep passing if Lance changed the layout
    while the scan started naming live blobs.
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
    """`_refs/tags/*.json` PINS a version — `cleanup_old_versions` exempts tagged versions for that
    reason, so a reclaimer acting on a tag would unpin published data and then free the versions the
    tag was protecting.

    The exclusion is `rel.startswith("_refs/")` where `rel` came out of `posixpath.relpath` over a
    `bucket/key` path. That is the comparison this test exercises and the local suite cannot.
    """
    fs = s3_filesystem(settings.storage_options())
    tags = fs.get_file_info(pafs.FileSelector(f"{estate.ctl}/plain/_refs", allow_not_found=True, recursive=True))
    assert [t.path for t in tags if t.path.endswith(".json")], "the fixture must really have written a tag file on S3"
    assert not any(o.path.startswith("_refs/") for o in scanned), f"a ref was reported as an orphan: {[o.path for o in scanned if o.path.startswith('_refs/')]}"


def test_the_version_index_and_reserved_marker_are_not_reported(estate: Estate, settings: MaintenanceSettings, scanned: list[OrphanFile]) -> None:
    """A manifest is what MAKES a version live, so it can never be unreferenced while it is present,
    and `.lance-reserved` is a zero-byte structural marker no manifest ever names. Reporting either
    every run is how a report trains its reader to ignore it.

    Both halves are checked for PRESENCE first. `_versions/*.manifest` is Lance's own — five of them
    here, one per commit; `.lance-reserved` is planted by the `scanned` fixture (see its docstring).
    Without the presence checks this test would pass just as happily on an empty prefix.
    """
    fs = s3_filesystem(settings.storage_options())
    listed = {info.path for info in fs.get_file_info(pafs.FileSelector(f"{estate.ctl}/plain", allow_not_found=True, recursive=True))}
    assert any(p.endswith(".manifest") for p in listed), "the fixture must really have manifests on S3"
    assert f"{estate.ctl}/plain/.lance-reserved" in listed, "the reserved marker was not planted — this test would assert nothing"

    named = [o.path for o in scanned if o.path.startswith("_versions/") or o.path == ".lance-reserved"]
    assert named == [], f"the version index / reserved marker was reported: {named}"


def test_a_branch_is_refused_on_object_storage(estate: Estate, settings: MaintenanceSettings) -> None:
    """The one refusal whose MECHANISM is directory-shaped, and therefore genuinely different here.

    `_unscannable_reason` asks whether `<prefix>/tree` is a Directory. S3 has no directories — `tree/`
    is a shared key prefix, and a synthesised `Directory` FileInfo for it is a property of the store's
    listing behaviour. If the store answered `NotFound` the gate would open and every file of every
    branch would be reported as garbage (measured on the local suite: 6 of 7 findings, including the
    branch's own `data/*.lance`).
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
    # EXCLUDED, not failed: a branch is refused by shape, and no later try makes it scannable.
    assert result.excluded is True
