"""End-to-end catalog round-trip against a moto-mocked S3 (no object-store server needed).

Runs the real app + native backend + pylance data plane against an in-process
moto S3 server, exercising the full create → insert → count → query path on fake
Lance data. This is the deterministic, infra-free counterpart to the Docker e2e.
"""

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import lance
import pyarrow as pa
import pyarrow.ipc as ipc
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import decoded_path, normalise
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from tests import seeding
from tests.integration import residue_task
from tests.postgres_server import PostgresDatabase


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
BUCKET = "lance-moto"


@pytest.fixture(scope="module")
def moto_endpoint(moto_url: str) -> str:
    """The shared moto server, holding this module's bucket."""
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=BUCKET)
    return moto_url


def _client(moto_endpoint: str, monkeypatch: pytest.MonkeyPatch, **extra: str) -> Iterator[TestClient]:
    """The catalog app against moto, with `extra` overriding/adding env before settings are read."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{BUCKET}",
        "LANCE_S3_ENDPOINT": moto_endpoint,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "RASK_OIDC_ENABLED": "false",
        "RASK_FGA_ENABLED": "false",
        **extra,
    }.items():
        monkeypatch.setenv(key, value)  # auto-restored on teardown -> order-independent

    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


@pytest.fixture
def moto_client(moto_endpoint: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    yield from _client(moto_endpoint, monkeypatch)


@pytest.fixture
def moto_client_recoverable(moto_endpoint: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """`moto_client` with a GRACE PERIOD, so `drop` files a trash record instead of destroying.

    A separate fixture rather than a flag on the shared one: `trash_grace_days` defaults to 0 in code
    (`core/config.py`) and a grace period changes what `drop_table` MEANS for every caller, so the
    tests asserting destructive drops must keep the default. Turning it on per-test is also how a real
    deployment turns the feature on — the chart ships 7.
    """
    yield from _client(moto_endpoint, monkeypatch, LANCE_TRASH_GRACE_DAYS="7")


def test_catalog_roundtrip_on_moto_s3(moto_client: TestClient) -> None:
    assert moto_client.post("/v1/namespace/lance_catalog$m1/create", json={}).status_code == 200

    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "name": ["a", "b", "c"]})
    created = moto_client.post("/v1/table/lance_catalog$m1$t/create?mode=overwrite", content=encode_arrow_stream(rows), headers=ARROW)
    assert created.status_code == 200, created.text
    assert created.json()["location"].startswith(f"s3://{BUCKET}/")

    assert (
        moto_client.post(
            "/v1/table/lance_catalog$m1$t/insert?mode=append",
            content=encode_arrow_stream(pa.table({"id": pa.array([4], pa.int64()), "name": ["d"]})),
            headers=ARROW,
        ).status_code
        == 200
    )
    assert int(moto_client.post("/v1/table/lance_catalog$m1$t/count_rows", json={}).text) == 4

    query = moto_client.post("/v1/table/lance_catalog$m1$t/query", json={"k": 10, "filter": "id >= 2", "vector": {}})
    assert query.headers["content-type"].startswith("application/vnd.apache.arrow.file")
    assert ipc.open_file(pa.BufferReader(query.content)).read_all().num_rows == 3


def _create(client: TestClient, ident: str, rows: pa.Table, query: str = "") -> Any:
    """Create a table THROUGH its parent — a table whose namespace does not exist is refused (#118).

    Every test below used to post straight at the Arrow create door and get a 200, because that door
    was the one create path with no parent guard on it. Creating the namespace first is what a real
    caller has to do, so the tests do it too.
    """
    namespace = ident.rsplit("$", 1)[0]
    made = client.post(f"/v1/namespace/{namespace}/create", json={})
    assert made.status_code in {200, 409}, made.text
    return client.post(f"/v1/table/{ident}/create{query}", content=encode_arrow_stream(rows), headers=ARROW)


def _uuid(client: TestClient, ident: str) -> str:
    """The uuid the catalog minted for the table ([[LH-519]]), as DescribeTable answers it."""
    described = client.post(f"/v1/table/{ident}/describe", json={})
    assert described.status_code == 200, described.text
    properties = described.json().get("properties") or {}
    assert UUID_PROPERTY in properties, f"{ident} answers no uuid: {properties}"
    return str(properties[UUID_PROPERTY])


# --------------------------------------------------------------------------- #
# §4: a failed owner grant must not strand the table
# --------------------------------------------------------------------------- #


def test_create_compensates_when_the_owner_grant_fails(moto_client: TestClient) -> None:
    """The grant fails before the backend records the table ([[LH-588]]) → the create 5xxs AND no table stands, so the
    client's retry starts clean instead of hitting 'already exists' on a forever-ownerless table."""
    from lance_namespace import ServiceUnavailableError

    from catalog.api.authz import object_grants

    async def failing_seed(*_a: object, **_kw: object) -> None:
        raise ServiceUnavailableError("fga down mid-create")  # what a real FGA outage surfaces as

    rows = pa.table({"id": pa.array([1], pa.int64())})
    # The parent lands BEFORE the outage: namespace create seeds ownership too, so creating it under
    # the patch would fail the setup rather than the behaviour under test.
    assert moto_client.post("/v1/namespace/lance_catalog$comp/create", json={}).status_code == 200
    with pytest.MonkeyPatch.context() as mp:  # dedicated context — never the fixture's instance
        mp.setattr(object_grants, "seed_ownership", failing_seed)
        failed = moto_client.post("/v1/table/lance_catalog$comp$t/create", content=encode_arrow_stream(rows), headers=ARROW)
    assert failed.status_code == 503, failed.text  # the grant failure surfaces (compensation ran)
    # the compensation deleted the half-created table…
    assert moto_client.post("/v1/table/lance_catalog$comp$t/describe", json={}).status_code == 404
    # …so, with FGA "recovered", the plain retry succeeds
    retried = _create(moto_client, "lance_catalog$comp$t", rows)
    assert retried.status_code == 200, retried.text


# --------------------------------------------------------------------------- #
# diff2 F3: RETRY CONVERGENCE — every create door, not just the Arrow one
#
# The rule each test below asserts is the same one, and it is deliberately loose about WHICH way a
# door converges: after a failed grant, attempt 2 must leave the object USABLE or leave it GONE.
# Half-states are the defect. An object that exists natively but holds no tuples is invisible to
# every list (per-item FGA filtering), undroppable by everyone (`can_drop: owner`, and `owner from
# parent` cannot help because the seed writes the owner grant and the parent edge in ONE batch — so
# with neither written there is no inheritance path for any admin either), and permanently blocks
# its own id against the retry that would repair it.
#
# `seed_ownership` is patched, NOT the door's seam around it (`seed_before_write`): the
# compensating seam is the code under test, so stubbing it would assert nothing. The patch lands on the object_grants module global,
# which is exactly what the seam's internal call resolves.
# --------------------------------------------------------------------------- #


def _failing_seed_ctx(mp: pytest.MonkeyPatch) -> None:
    """Patch the grant to fail the way a real OpenFGA outage does (503 → ServiceUnavailableError)."""
    from lance_namespace import ServiceUnavailableError

    async def failing_seed(*_a: object, **_kw: object) -> None:
        raise ServiceUnavailableError("fga down mid-create")

    from catalog.api.authz import object_grants

    mp.setattr(object_grants, "seed_ownership", failing_seed)


def test_declare_converges_after_a_failed_grant(moto_client: TestClient) -> None:
    """A declared-only table holding no grant is one its declarer cannot see, drop or declare again (native
    `TableAlreadyExists`), reserving the id against everyone. The grant goes before the declaration's row
    ([[LH-588]]), so a failed grant leaves no row, and the retry converges."""
    assert moto_client.post("/v1/namespace/lance_catalog$f3d/create", json={}).status_code == 200
    with pytest.MonkeyPatch.context() as mp:
        _failing_seed_ctx(mp)
        failed = moto_client.post("/v1/table/lance_catalog$f3d$t/declare", json={})
    assert failed.status_code == 503, failed.text
    # GONE, not stranded — so the id is free…
    assert moto_client.post("/v1/table/lance_catalog$f3d$t/describe", json={}).status_code == 404
    # …and the plain retry converges with FGA recovered.
    assert moto_client.post("/v1/table/lance_catalog$f3d$t/declare", json={}).status_code == 200


def test_undrop_restores_the_table_under_its_uuid_and_grants_the_undropper_nothing(moto_client_recoverable: TestClient) -> None:
    """UNDROP IS A PURE RESTORE (owner ruling, diff2 F10 item 4b).

    A door that seeded ownership here would make whoever pressed the button an owner. A
    recoverable drop deliberately KEEPS the table's tuples (#75 — the owner is the one person who
    needs to undrop it), so the original owner's grants are already live by the time undrop runs: the
    seed restored nothing and only ADDED the caller. Anna drops a table, Bob undrops it, and the
    estate silently gained a second owner with no grant ever having been made.

    The table comes back as itself, under the uuid the catalog minted for it ([[LH-519]]): the drop kept
    its location's claim for the undrop.

    Asserted at the seam rather than by reading tuples, because this suite runs with FGA off — the
    question is whether the door REACHES for a grant at all, and a tuple assertion would be vacuous
    here for the wrong reason.
    """
    from catalog.api.authz import object_grants

    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert moto_client_recoverable.post("/v1/namespace/lance_catalog$f3u/create", json={}).status_code == 200
    assert _create(moto_client_recoverable, "lance_catalog$f3u$t", rows).status_code == 200
    minted = _uuid(moto_client_recoverable, "lance_catalog$f3u$t")
    assert moto_client_recoverable.post("/v1/table/lance_catalog$f3u$t/drop", json={}).status_code == 200

    seeded: list[object] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(object_grants, "seed_ownership", lambda *a, **kw: seeded.append(kw or a))  # noqa: ARG005
        recovered = moto_client_recoverable.post("/management/v1/table/lance_catalog$f3u$t/undrop", json={})

    assert recovered.status_code == 200, recovered.text
    assert seeded == [], "undrop granted ownership to the caller — it is a restore, not a claim"
    assert int(moto_client_recoverable.post("/v1/table/lance_catalog$f3u$t/count_rows", json={}).text) == 1
    assert _uuid(moto_client_recoverable, "lance_catalog$f3u$t") == minted, "the undropped table answers another uuid"


def test_an_undrop_that_ended_before_its_row_was_deleted_is_finished_by_its_retry(moto_client_recoverable: TestClient) -> None:
    """An undrop that ends between its registration and its row's deletion leaves a live table whose row still says
    dropped, which maintenance leaves alone as a table the trash keeps. The retry answers 200 and deletes the row,
    where the name it restores is already taken by the table itself."""
    from catalog.services import trashing

    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert moto_client_recoverable.post("/v1/namespace/lance_catalog$f3c/create", json={}).status_code == 200
    assert _create(moto_client_recoverable, "lance_catalog$f3c$t", rows).status_code == 200
    assert moto_client_recoverable.post("/v1/table/lance_catalog$f3c$t/drop", json={}).status_code == 200

    with pytest.MonkeyPatch.context() as mp:

        def _die(*_a: object, **_kw: object) -> None:
            raise OSError("ended before the row was deleted")

        mp.setattr(trashing, "confirm_undrop", _die)
        with pytest.raises(OSError, match="ended before the row was deleted"):
            moto_client_recoverable.post("/management/v1/table/lance_catalog$f3c$t/undrop", json={})

    assert int(moto_client_recoverable.post("/v1/table/lance_catalog$f3c$t/count_rows", json={}).text) == 1
    assert moto_client_recoverable.get("/management/v1/table/lance_catalog$f3c$t/tasks").json() != []

    retried = moto_client_recoverable.post("/management/v1/table/lance_catalog$f3c$t/undrop", json={})
    assert retried.status_code == 200, retried.text
    assert moto_client_recoverable.get("/management/v1/table/lance_catalog$f3c$t/tasks").json() == [], "the row still says dropped"
    assert int(moto_client_recoverable.post("/v1/table/lance_catalog$f3c$t/count_rows", json={}).text) == 1


def test_register_undo_deregisters_and_never_deletes_the_bytes(moto_client: TestClient, moto_endpoint: str) -> None:
    """REGISTER attaches bytes that already existed and are not ours to destroy, so its undo is
    `deregister`, never `drop`. This is the test that would catch someone "simplifying" the four
    undo callbacks into one shared drop: the retry must converge AND the data must survive.

    The bytes are a pipeline's, written outside the catalog's doors and outside its layout: a table the catalog made
    lives in a uuid directory, which no registration may name ([[LH-520]]). The table registered over them is a new
    one, under a new uuid ([[LH-519]], ADR 0173 §2)."""
    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
    assert moto_client.post("/v1/namespace/lance_catalog$f3r/create", json={}).status_code == 200
    relative = f"f3r-outside/{uuid.uuid4().hex[:8]}"
    options = lance_storage_options(moto_endpoint, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
    lance.write_dataset(rows, f"s3://{BUCKET}/{relative}", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)

    with pytest.MonkeyPatch.context() as mp:
        _failing_seed_ctx(mp)
        failed = moto_client.post("/v1/table/lance_catalog$f3r$copy/register", json={"location": relative})
    assert failed.status_code == 503, failed.text
    # The catalog object this request made is gone…
    assert moto_client.post("/v1/table/lance_catalog$f3r$copy/describe", json={}).status_code == 404
    # …and the retry converges…
    assert moto_client.post("/v1/table/lance_catalog$f3r$copy/register", json={"location": relative}).status_code == 200
    # …onto bytes the undo did NOT delete: the three rows are still there.
    assert int(moto_client.post("/v1/table/lance_catalog$f3r$copy/count_rows", json={}).text) == 3


# --------------------------------------------------------------------------- #
# spec 0.9: describe-at-tag — resolved by the CATALOG (the native backend silently ignores `tag`)
# --------------------------------------------------------------------------- #


def test_describe_at_tag_resolves_via_the_catalog(moto_client: TestClient) -> None:
    """The native dir backend at pylance 8.0.0 IGNORES a describe `tag` (probed: a nonexistent tag
    described the LATEST version, no error) — so the catalog must resolve tag→version itself. Pins:
    tag describes the TAGGED version, a tag naming a branch's version is refused with the code a `branch`
    gets rather than described as main at that number, unknown tag 404s (never silently the latest),
    tag+version 400s (spec: mutually exclusive)."""
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert _create(moto_client, "lance_catalog$dtag$t", rows).status_code == 200
    assert (
        moto_client.post(
            "/v1/table/lance_catalog$dtag$t/insert?mode=append",
            content=encode_arrow_stream(pa.table({"id": pa.array([2], pa.int64())})),
            headers=ARROW,
        ).status_code
        == 200
    )  # → v2 on disk; v1 is history
    assert moto_client.post("/v1/table/lance_catalog$dtag$t/tags/create", json={"tag": "stable", "version": 1}).status_code == 200
    # work@2 holds [1, 3] where main@2 holds [1, 2]: branch histories are numbered independently
    # (`lance_docs/lance/guide/tags_and_branches.md` § Branches), so `keep`'s number alone names main's snapshot.
    assert moto_client.post("/v1/table/lance_catalog$dtag$t/branches/create", json={"name": "work", "from_version": 1}).status_code == 200
    on_work = encode_arrow_stream(pa.table({"id": pa.array([3], pa.int64())}))
    assert moto_client.post("/v1/table/lance_catalog$dtag$t/insert?branch=work", content=on_work, headers=ARROW).status_code == 200
    assert moto_client.post("/v1/table/lance_catalog$dtag$t/tags/create", json={"tag": "keep", "version": 2, "branch": "work"}).status_code == 200

    tagged = moto_client.post("/v1/table/lance_catalog$dtag$t/describe?tag=stable&load_detailed_metadata=true", json={})
    assert tagged.status_code == 200, tagged.text
    assert tagged.json()["version"] == 1  # the TAGGED version, not the latest
    latest = moto_client.post("/v1/table/lance_catalog$dtag$t/describe?load_detailed_metadata=true", json={})
    assert latest.json()["version"] == 2  # untagged describe unchanged

    # The response has no field to name a branch, so a described work@2 would read as main@2 to its caller.
    on_branch = moto_client.post("/v1/table/lance_catalog$dtag$t/describe?tag=keep&load_detailed_metadata=true", json={})
    assert on_branch.status_code == 406, on_branch.text
    assert on_branch.json()["code"] == 0
    assert "tag 'keep' names version 2 of branch 'work'" in on_branch.json()["detail"]

    missing = moto_client.post("/v1/table/lance_catalog$dtag$t/describe?tag=nope", json={})
    assert missing.status_code == 404, missing.text  # unknown tag is an ERROR, never silently latest
    both = moto_client.post("/v1/table/lance_catalog$dtag$t/describe?tag=stable&version=2", json={})
    assert both.status_code == 400, both.text  # spec 0.9: tag and version are mutually exclusive


def test_describe_honours_a_version_pin_sent_in_the_spec_body(moto_client: TestClient) -> None:
    """Against REAL bytes: the spec puts `version`/`tag`/`vend_credentials` in the request BODY, and this
    route once bound them as query params only — so a generic client's pin was read, ignored, and answered
    with the latest version. The mock-namespace tests assert what we hand the backend; this one asserts the
    version that actually comes back off disk."""
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert _create(moto_client, "lance_catalog$dbody$t", rows).status_code == 200
    assert (
        moto_client.post(
            "/v1/table/lance_catalog$dbody$t/insert?mode=append",
            content=encode_arrow_stream(pa.table({"id": pa.array([2], pa.int64())})),
            headers=ARROW,
        ).status_code
        == 200
    )  # → v2 on disk; v1 is history
    assert moto_client.post("/v1/table/lance_catalog$dbody$t/tags/create", json={"tag": "stable", "version": 1}).status_code == 200

    pinned = moto_client.post("/v1/table/lance_catalog$dbody$t/describe", json={"version": 1, "load_detailed_metadata": True})
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["version"] == 1  # the PINNED version, not the latest

    tagged = moto_client.post("/v1/table/lance_catalog$dbody$t/describe", json={"tag": "stable", "load_detailed_metadata": True})
    assert tagged.status_code == 200, tagged.text
    assert tagged.json()["version"] == 1  # a body tag resolves exactly like the query tag

    latest = moto_client.post("/v1/table/lance_catalog$dbody$t/describe", json={"load_detailed_metadata": True})
    assert latest.json()["version"] == 2  # an unpinned body still answers latest


# --------------------------------------------------------------------------- #
# §4: every create door refuses a table whose namespace does not exist (#118)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("door", "post"),
    [
        ("arrow-create", lambda c: c.post("/v1/table/lance_catalog$ghostns$t9/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW)),
        ("declare", lambda c: c.post("/v1/table/lance_catalog$ghostns$t9/declare", json={"schema": {"fields": []}})),
        ("register", lambda c: c.post("/v1/table/lance_catalog$ghostns$t9/register", json={"location": "nope.lance"})),
    ],
)
def test_no_create_door_admits_a_table_whose_namespace_does_not_exist(moto_client: TestClient, door: str, post: Any) -> None:
    """Parametrized over the doors ON PURPOSE. The guard existed for three of four and the Arrow one
    wrote real datasets into namespaces that were never created (#118) — a hole that survived because
    the guard's tests drove the helper directly and never a door. These drive the HTTP surface, so
    deleting the call from any single endpoint reds exactly one case.
    """
    refused = post(moto_client)
    assert refused.status_code == 404, f"{door} admitted a parentless table: {refused.text}"
    assert "ghostns" in refused.text, f"{door}'s refusal does not name the missing namespace"
    # …and nothing was written: the table is not there to describe, nor listed under the ghost.
    assert moto_client.post("/v1/table/lance_catalog$ghostns$t9/describe", json={}).status_code == 404


def test_the_rename_destination_must_have_a_real_namespace_too(moto_client: TestClient) -> None:
    """Rename is a create at the destination — moving a table into a namespace that does not exist
    orphans it exactly as creating it there would."""
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert _create(moto_client, "lance_catalog$rn$t", rows).status_code == 200

    moved = moto_client.post("/v1/table/lance_catalog$rn$t/rename", json={"new_table_name": "t", "new_namespace_id": ["lance_catalog", "ghostdest"]})
    assert moved.status_code == 404, moved.text
    assert "ghostdest" in moved.text
    assert moto_client.post("/v1/table/lance_catalog$rn$t/describe", json={}).status_code == 200, "the source was lost"


# --------------------------------------------------------------------------- #
# A dropped table's name is free again (ADR 0173 §8)
# --------------------------------------------------------------------------- #


def test_a_destructive_drop_frees_the_id_for_a_new_table_under_a_new_uuid(moto_client: TestClient) -> None:
    """A DESTRUCTIVE drop (the code default, grace=0) revokes the tuples with the table, and a create at
    its name succeeds. The table created there is a new one, so the catalog mints it a new uuid
    ([[LH-519]], ADR 0173 §2)."""
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert _create(moto_client, "lance_catalog$nobleed$t", rows).status_code == 200
    dropped = _uuid(moto_client, "lance_catalog$nobleed$t")
    assert moto_client.post("/v1/table/lance_catalog$nobleed$t/drop", json={}).status_code == 200
    assert _create(moto_client, "lance_catalog$nobleed$t", rows).status_code == 200
    assert _uuid(moto_client, "lance_catalog$nobleed$t") != dropped, "the re-created table answers the dropped table's uuid"


def _objects_under(moto_endpoint: str, key: str) -> list[str]:
    """Every object the bucket holds under ``key/``, directory markers included."""
    s3 = boto3.client("s3", endpoint_url=moto_endpoint, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"{key}/")
    return [entry["Key"] for page in pages for entry in page.get("Contents", [])]


def _destroy_by_table_door(client: TestClient, namespace: str, table: str) -> Any:
    return client.post(f"/v1/table/{namespace}${table}/drop?purge=true", json={})


def _destroy_by_namespace_cascade(client: TestClient, namespace: str, _table: str) -> Any:
    return client.post(f"/v1/namespace/{namespace}/drop?purge=true", json={"behavior": "Cascade"})


@pytest.mark.parametrize(
    "destroy", [pytest.param(_destroy_by_table_door, id="table-drop"), pytest.param(_destroy_by_namespace_cascade, id="namespace-cascade")]
)
@pytest.mark.parametrize("shape", ["nested", "non-ascii", "declared"])
def test_a_destructive_drop_deletes_no_dataset_in_the_request_and_its_trash_task_leaves_no_byte(  # noqa: PLR0913 — the case and what it reads
    moto_client: TestClient,
    moto_endpoint: str,
    destroy: Callable[[TestClient, str, str], Any],
    shape: str,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """[[LH-532]] DropTable deletes the table's data (``lance_docs/ns_catalog/spec.yaml:498``), at the key its location
    decodes to, which is where Lance keeps it. A table registered at a nested location or under a non-ASCII name keeps
    its bytes where the ``dir`` backend's own drop does not look (``Path::join`` percent-encodes the location); a
    declared table holds only its reservation marker.

    No request deletes a table's bytes ([[LH-618]]): the drop answers 200 with every object of a dataset still in place
    and, at the table's own door, the id its deletion is tracked by (``spec.yaml`` DropTableRequest), and the table's
    trash task then leaves nothing under the location, as stored or as spelled, and no row of the table. A declared
    table holds no data, so its marker goes with the drop."""
    prefix = uuid.uuid4().hex[:8]
    namespace = f"lance_catalog$lh532{prefix}"
    assert moto_client.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
    if shape == "declared":
        made = moto_client.post(f"/v1/table/{namespace}$t/declare", json={})
    else:
        relative = f"{prefix}-outside/held" if shape == "nested" else f"{prefix}-räksmörgås"
        options = lance_storage_options(moto_endpoint, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        rows = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
        lance.write_dataset(rows, f"s3://{BUCKET}/{relative}", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
        made = moto_client.post(f"/v1/table/{namespace}$t/register", json={"location": relative})
    assert made.status_code == 200, made.text
    described = moto_client.post(f"/v1/table/{namespace}$t/describe", json={})
    assert described.status_code == 200, described.text
    location = str(described.json()["location"])
    stored, spelled = decoded_path(location).partition("/")[2], normalise(location).partition("/")[2]
    held = _objects_under(moto_endpoint, stored)
    assert held, f"nothing was written at {stored}, so the drop would prove nothing"
    table_uuid = _uuid(moto_client, f"{namespace}$t")

    dropped = destroy(moto_client, namespace, "t")

    assert dropped.status_code == 200, dropped.text
    # The table's own door answers the id its deletion is tracked by; a declared table's marker went with the request.
    tracked = f"{namespace}$t${table_uuid}" if shape != "declared" and destroy is _destroy_by_table_door else None
    assert (_objects_under(moto_endpoint, stored), dropped.json().get("transaction_id")) == ([] if shape == "declared" else held, tracked)
    if shape != "declared":
        residue_task.reclaim(moto_client, maintenance_database, catalog_database.url, table_uuid, residue_task.settings_on(moto_endpoint, BUCKET))
    assert {path: _objects_under(moto_endpoint, path) for path in {stored, spelled}} == {path: [] for path in {stored, spelled}}, "the drop left bytes"
    assert moto_client.post(f"/v1/table/{namespace}$t/describe", json={}).status_code == 404


def _age_the_claim(moto_endpoint: str, location: str) -> None:
    """Move the claim on ``location`` and its fence back past the lease, as the claim store's own clock would after it."""
    import json
    from datetime import UTC, datetime

    from lakehouse.records.location_claims import LEASE, claim_key

    s3 = boto3.client("s3", endpoint_url=moto_endpoint, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    key = claim_key(location)
    claim = json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    lapsed = (datetime.now(UTC) - LEASE * 2).isoformat()
    claim["claimed_at"] = lapsed
    if claim.get("fence"):
        claim["fence"]["at"] = lapsed
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(claim).encode())


def test_a_destructive_drop_keeps_the_bytes_held_until_the_purge(moto_client: TestClient, moto_endpoint: str, catalog_database: PostgresDatabase) -> None:
    """[[LH-532]] A destructive drop files a residue trash record before the row goes and leaves the bytes to the purge.
    Until the purge ends it the record stands and keeps the location's claim, once the drop's fence lapses too: no
    register adopts the bytes, and no undrop restores them."""
    prefix = uuid.uuid4().hex[:8]
    namespace = f"lance_catalog$lh532r{prefix}"
    assert moto_client.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
    relative = f"{prefix}-residue/held"
    options = lance_storage_options(moto_endpoint, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    lance.write_dataset(rows, f"s3://{BUCKET}/{relative}", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
    registered = moto_client.post(f"/v1/table/{namespace}$t/register", json={"location": relative})
    assert registered.status_code == 200, registered.text
    table_uuid = _uuid(moto_client, f"{namespace}$t")
    location = str(moto_client.post(f"/v1/table/{namespace}$t/describe", json={}).json()["location"])
    stored = decoded_path(location).partition("/")[2]

    dropped = moto_client.post(f"/v1/table/{namespace}$t/drop?purge=true", json={})

    assert dropped.status_code == 200, dropped.text
    assert _objects_under(moto_endpoint, stored), "the request deleted the bytes, so the residue would prove nothing"
    record = seeding.read_trash(catalog_database.url, table_uuid)
    assert record is not None and record["residue"] and decoded_path(record["location"]) == decoded_path(location), record
    held = "equals, contains or sits under another table's location"
    fenced = moto_client.post(f"/v1/table/{namespace}$adopter/register", json={"location": relative})
    assert fenced.status_code == 400 and held in fenced.json()["detail"], f"a register adopted the bytes under the fence: {fenced.text}"
    _age_the_claim(moto_endpoint, location)
    lapsed = moto_client.post(f"/v1/table/{namespace}$adopter/register", json={"location": relative})
    assert lapsed.status_code == 400 and held in lapsed.json()["detail"], f"a register adopted the bytes once the fence lapsed: {lapsed.text}"
    undropped = moto_client.post(f"/management/v1/table/{namespace}$t/undrop", json={})
    assert undropped.status_code == 409, undropped.text
    assert "a destructive drop left its bytes for the purge" in undropped.json()["detail"], undropped.text


def test_a_trash_task_the_purge_refuses_holds_itself_for_a_wait_that_doubles(
    moto_client: TestClient, moto_endpoint: str, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    """What a destroying drop left is deleted only by its task, so a task the purge refuses must come back: it holds
    itself for the retry wait, doubled for each refusal counted on the row, and the bytes and the row stay. Refused
    here by maintenance reading another bucket than the table's, a location outside what it maintains."""
    namespace = f"lance_catalog$lh618w{uuid.uuid4().hex[:8]}"
    assert moto_client.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
    created = moto_client.post(f"/v1/table/{namespace}$t/create", content=encode_arrow_stream(pa.table({"id": pa.array([1, 2], pa.int64())})), headers=ARROW)
    assert created.status_code == 200, created.text
    table_uuid = _uuid(moto_client, f"{namespace}$t")
    assert moto_client.post(f"/v1/table/{namespace}$t/drop?purge=true", json={}).status_code == 200
    elsewhere = residue_task.settings_on(moto_endpoint, f"elsewhere-{uuid.uuid4().hex[:8]}", control_root=f"s3://{BUCKET}")
    waits = []

    for _ in range(2):
        asked = datetime.now(UTC)
        held = residue_task.run_once(moto_client, maintenance_database, table_uuid, elsewhere).held
        waits.append([round((at - asked).total_seconds() / elsewhere.retry_seconds) for _, at in held])

    record = seeding.read_trash(catalog_database.url, table_uuid)
    assert (waits, record is not None and record["residue"]) == ([[1], [2]], True), (waits, record)


class _BaseReadsFail:
    """The object client, failing every read of a base record with ``failure``, the store's own answer to it."""

    def __init__(self, client: Any, failure: Exception) -> None:
        self._client = client
        self._failure = failure

    def get_object(self, **request: Any) -> Any:
        if "_bases/" in str(request["Key"]):
            raise self._failure
        return self._client.get_object(**request)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


@pytest.mark.parametrize(
    ("status", "code"), [pytest.param(403, "AccessDenied", id="the-store-refused"), pytest.param(503, "SlowDown", id="the-store-did-not-answer")]
)
def test_a_drop_whose_base_record_the_store_fails_to_read_drops_nothing_and_answers_503(
    moto_client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int, code: str
) -> None:
    """A drop reads the table's base record before anything changes; a read the store refuses or does not answer drops
    nothing and is the spec's 503 either way, the store's own failure reaching the drop as the family's error."""
    from botocore.exceptions import ClientError

    from lakehouse.storage import conditional_records

    rows = pa.table({"id": pa.array([1], pa.int64())})
    table = f"lance_catalog$baseread{uuid.uuid4().hex[:8]}$t"
    assert _create(moto_client, table, rows).status_code == 200
    answer: Any = {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}}
    failure = ClientError(answer, "GetObject")
    real_client = conditional_records.object_client
    monkeypatch.setattr(conditional_records, "object_client", lambda options: _BaseReadsFail(real_client(options), failure))

    dropped = moto_client.post(f"/v1/table/{table}/drop?purge=true", json={})

    monkeypatch.undo()
    assert (dropped.status_code, dropped.json()["code"]) == (503, 17), dropped.text
    assert "drop_data_directories_unread" in caplog.messages
    assert moto_client.post(f"/v1/table/{table}/describe", json={}).status_code == 200, "a drop that could not read its base record dropped the table"


# --------------------------------------------------------------------------- #
# ADR 0146 — the deadline ends the recovery
#
# A recoverable drop is a DeregisterTable whose bytes stay for re-registration until `expires_at`; past it the table is
# in DropTable's state, its data deleted asynchronously by the purge. So an undrop past the deadline is refused even
# while the bytes are still on storage, and `/tasks` reports the deadline as the end of the window.
# --------------------------------------------------------------------------- #


def test_an_expired_drop_does_not_undrop_while_its_bytes_await_the_purge(moto_client_recoverable: TestClient, catalog_database: PostgresDatabase) -> None:
    """Past the deadline, before the purge, the bytes are there and the undrop is refused 409 naming the deadline, and
    the table stays dropped."""
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    assert moto_client_recoverable.post("/v1/namespace/lance_catalog$exp/create", json={}).status_code == 200
    assert _create(moto_client_recoverable, "lance_catalog$exp$t", rows).status_code == 200
    dropped = _uuid(moto_client_recoverable, "lance_catalog$exp$t")
    assert moto_client_recoverable.post("/v1/table/lance_catalog$exp$t/drop", json={}).status_code == 200

    seeding.age_trash(catalog_database.url, dropped, by=timedelta(days=30))

    tasks = moto_client_recoverable.get("/management/v1/table/lance_catalog$exp$t/tasks").json()
    assert tasks and tasks[0]["expired"] is True
    undropped = moto_client_recoverable.post("/management/v1/table/lance_catalog$exp$t/undrop", json={})
    assert undropped.status_code == 409, undropped.text
    assert "grace period ended" in undropped.json()["detail"], undropped.text
    assert moto_client_recoverable.post("/v1/table/lance_catalog$exp$t/describe", json={}).status_code == 404


def test_a_live_deadline_is_not_reported_as_expired(moto_client_recoverable: TestClient) -> None:
    """The flag must distinguish 'you have a week' from 'go now', or it is noise."""
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert moto_client_recoverable.post("/v1/namespace/lance_catalog$live/create", json={}).status_code == 200
    assert _create(moto_client_recoverable, "lance_catalog$live$t", rows).status_code == 200
    assert moto_client_recoverable.post("/v1/table/lance_catalog$live$t/drop", json={}).status_code == 200

    tasks = moto_client_recoverable.get("/management/v1/table/lance_catalog$live$t/tasks").json()
    assert tasks and tasks[0]["expired"] is False
    assert tasks[0]["expires_at"]
