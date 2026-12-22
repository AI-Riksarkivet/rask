"""Two warehouses of one project keep their tables, names and readers apart on the deployed catalog.

Both are this module's own, each on a bucket the catalog makes when the warehouse is created. The buckets are listed as
the suites' store identity, whose policy covers every bucket (`deploy/values-e2e-suites.yaml`).
"""

import json
import os
import time
from collections.abc import Iterator

import pyarrow as pa
import pyarrow.fs as pafs
import pytest
import tenants
from byo_scenario import CATALOG, DEX, Identity, ok
from lance_namespace import ErrorCode
from pydantic import BaseModel, ConfigDict
from refusals import assert_refused, body_of, described
from scratch_tenant import Tenant, provisioned
from store_identity import store_options

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from lakehouse.problems.envelope import PROBLEM_JSON
from lakehouse.storage.options import s3_filesystem


S3 = os.environ.get("LANCE_E2E_S3", "")
#: The person granted on the second warehouse's namespace: a user the estate's Dex knows, with nothing else in the
#: scratch project.
OTHER_USER = os.environ.get("LANCE_E2E_CONSUMER_USER", "bob@example.com")
#: The namespace name both warehouses hold.
SAME_NAME = "sales"
#: How long a grant written to the store may take to reach every check.
SETTLE_SECONDS = float(os.environ.get("LANCE_E2E_SETTLE_SECONDS", "120"))

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not (CATALOG and DEX and S3), reason="set LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX and LANCE_E2E_S3 (a deployed estate)"),
]


def _list_bucket(bucket: str) -> list[str]:
    fs = s3_filesystem(store_options(S3))
    return [info.path for info in fs.get_file_info(pafs.FileSelector(bucket, allow_not_found=True, recursive=True))]


def _rows(count: int) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(list(range(count)), pa.int64())}))


def _counted(identity: Identity, table: str) -> tuple[int, int | None]:
    """What the catalog answers `identity` for `table`'s row count: the status, and the count or the refusal's spec code."""
    answer = identity.http.post(f"{CATALOG}/v1/table/{table}/count_rows", json={}, timeout=60)
    if answer.status_code == 200:
        return 200, int(answer.text)
    return answer.status_code, json.loads(body_of(answer)).get("code")


class SameNames(BaseModel):
    """The two warehouses that each hold `sales$t`, and the person granted `reader` on each one's `sales`."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    first: str
    second: str
    readers: dict[str, Identity]


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    yield from provisioned("whiso", grants=())


@pytest.fixture(scope="module")
def second_warehouse(tenant: Tenant) -> Iterator[str]:
    """A second warehouse of the scratch project, on a bucket of its own, deleted with that bucket at the end."""
    warehouse = tenants.stamped("whiso")
    tenants.record(warehouse, kind="warehouse")
    try:
        answer = ok(tenant.admin.http.post(f"{CATALOG}/management/v1/warehouses", json={"id": warehouse, "project": tenant.project}, timeout=30))
        assert answer["root_uri"] == f"s3://{warehouse}", f"a second warehouse was not given a bucket of its own: {answer}"
        yield warehouse
    finally:
        params = {"cascade": "true", "purge_bucket": "true", "force": "true"}
        ok(tenant.admin.http.delete(f"{CATALOG}/management/v1/warehouses/{warehouse}", params=params, timeout=120))
        tenants.forget(warehouse)


@pytest.fixture(scope="module")
def same_names(tenant: Tenant, second_warehouse: str) -> SameNames:
    """`sales$t` in each warehouse, with one row in the first and two in the second, each granted to a reader of its own.

    Yields once both grants are seen by the catalog's checks.
    """
    admin, other = tenant.admin, Identity.person(OTHER_USER)
    readers = {tenant.project: tenant.job, second_warehouse: other}
    for rows, (warehouse, reader) in enumerate(readers.items(), start=1):
        namespace = f"{warehouse}${SAME_NAME}"
        ok(admin.http.post(f"{CATALOG}/v1/namespace/{namespace}/create", json={}, timeout=60))
        table = f"{namespace}$t"
        ok(admin.http.post(f"{CATALOG}/v1/table/{table}/create", data=_rows(rows), headers={"content-type": ARROW_STREAM_MEDIA_TYPE}, timeout=60))
        ok(admin.http.post(f"{CATALOG}/management/v1/namespace/{namespace}/access/grant", json={"user": reader.principal, "relation": "reader"}, timeout=60))
        deadline = time.monotonic() + SETTLE_SECONDS
        while _counted(reader, table) != (200, rows):
            assert time.monotonic() < deadline, f"{reader.principal}'s grant on {namespace} was not seen within {SETTLE_SECONDS:.0f} s"
            time.sleep(1)
    return SameNames(first=tenant.project, second=second_warehouse, readers=readers)


def _root_listing(identity: Identity) -> list[str]:
    """Every warehouse the root's `ListNamespaces` shows `identity`, over all its pages."""
    found: list[str] = []
    params: dict[str, str] = {}
    while True:
        page = ok(identity.http.get(f"{CATALOG}/v1/namespace/$/list", params=params, timeout=60))
        found += page["namespaces"]
        if not page.get("page_token"):
            return sorted(found)
        params["page_token"] = str(page["page_token"])


def test_a_table_lands_in_its_warehouses_bucket_and_in_no_other(tenant: Tenant, second_warehouse: str) -> None:
    table = f"{tenant.namespace}$e2etbl"

    created = ok(
        tenant.admin.http.post(
            f"{CATALOG}/v1/table/{table}/create",
            data=encode_arrow_stream(pa.table({"id": pa.array([1, 2, 3], pa.int64())})),
            headers={"content-type": ARROW_STREAM_MEDIA_TYPE},
            timeout=60,
        )
    )

    # A table's directory is named by its uuid, which its create answers, so the buckets are searched for that.
    bucket, _, key = str(created["location"]).removeprefix("s3://").partition("/")
    assert bucket == tenant.project, f"a table under a namespace of warehouse {tenant.project} was located in {bucket!r}"
    assert any(path.startswith(f"{bucket}/{key}/_versions/") for path in _list_bucket(bucket)), f"no manifest of {table} in {bucket}"
    assert not any(key in path for path in _list_bucket(second_warehouse)), f"{table}'s bytes reached the other warehouse's bucket"


def test_two_warehouses_hold_the_same_name_each_read_only_by_its_own_grant_holders(same_names: SameNames) -> None:
    warehouses = (same_names.first, same_names.second)

    read = {(held, asked): _counted(same_names.readers[held], f"{asked}${SAME_NAME}$t") for held in warehouses for asked in warehouses}

    refused = (403, ErrorCode.PERMISSION_DENIED)
    first, second = warehouses
    assert read == {(first, first): (200, 1), (first, second): refused, (second, first): refused, (second, second): (200, 2)}


def test_a_caller_holding_nothing_on_a_warehouse_is_answered_alike_for_any_name_in_it(tenant: Tenant, same_names: SameNames) -> None:
    """A caller with no grant there describes a table that exists, one that does not, and one in a warehouse that does not.

    All three refusals are the same, so none tells which of them exists.
    """
    held = f"{same_names.second}${SAME_NAME}$t"
    sent = {"held": held, "absent": f"{same_names.second}${SAME_NAME}$absent", "no-warehouse": f"{tenant.project}-none${SAME_NAME}$t"}
    admin = dict(tenant.admin.http.headers)
    standing = described(CATALOG, held, admin)
    foreign = {standing["location"], standing["properties"][UUID_PROPERTY], tenant.admin.principal, same_names.readers[same_names.second].principal}

    answers = {
        case: assert_refused(
            lambda name=name: tenant.job.http.post(f"{CATALOG}/v1/table/{name}/describe", json={}, timeout=60),
            status=403,
            code=ErrorCode.PERMISSION_DENIED,
            unchanged=lambda: described(CATALOG, held, admin),
            foreign=foreign,
        )
        for case, name in sent.items()
    }

    def shape(case: str) -> tuple[str, str]:
        """The answer's media type, and its body without `instance` and with the id the caller sent blanked."""
        body = {key: value for key, value in answers[case].json().items() if key != "instance"}
        return answers[case].headers["content-type"], json.dumps(body, sort_keys=True).replace(sent[case], "<sent>")

    held_shape = shape("held")
    assert {case: shape(case) for case in sent} == dict.fromkeys(sent, (PROBLEM_JSON, held_shape[1]))


def test_the_root_lists_each_caller_the_warehouses_it_may_see(tenant: Tenant, same_names: SameNames) -> None:
    """Only this module's warehouses are compared: the estate is shared, and other runs hold warehouses of their own."""
    made = {same_names.first, same_names.second}
    callers = {"admin": tenant.admin, "first-reader": same_names.readers[same_names.first], "second-reader": same_names.readers[same_names.second]}

    seen = {who: sorted(set(_root_listing(identity)) & made) for who, identity in callers.items()}

    assert seen == {"admin": sorted(made), "first-reader": [same_names.first], "second-reader": [same_names.second]}
