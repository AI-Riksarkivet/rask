"""A vended credential reaches its own table at its own tier, and the store refuses it everywhere else.

A job that may write one table of tenant B takes its credential and points a plain S3 client at other tables. The catalog
is not on that path, so the store's evaluation of the session policy is all that refuses it, and moto does not evaluate
one. Each key attacked lies under a real table's location as `describe` answers it.
"""

import os
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

import boto3
import pyarrow as pa
import pytest
from botocore.client import Config
from botocore.exceptions import ClientError
from byo_scenario import CATALOG, DEX, Identity, ok
from pydantic import BaseModel
from scratch_tenant import Tenant, provisioned

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.storage.options import ENDPOINT


S3 = os.environ.get("LANCE_E2E_S3", "")
REFUSED = ("AccessDenied", "AccessDeniedException")

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not (CATALOG and DEX and S3), reason="set LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX and LANCE_E2E_S3 (a deployed estate)"),
]


class Placed(BaseModel):
    """A table, and the bucket and key prefix where `describe` says its bytes are."""

    table: str
    bucket: str
    prefix: str


class Estates(BaseModel):
    """Tenant A's table, and tenant B's two tables in one bucket."""

    a: Placed
    b: Placed
    b_sibling: Placed


def _create(tenant: Tenant, name: str) -> Placed:
    """Create `name` in the tenant's namespace as its admin; where the catalog put it."""
    table = f"{tenant.namespace}${name}"
    ok(
        tenant.admin.http.post(
            f"{CATALOG}/v1/table/{table}/create",
            data=encode_arrow_stream(pa.table({"id": pa.array([1, 2, 3], pa.int64())})),
            headers={"content-type": ARROW_STREAM_MEDIA_TYPE},
            timeout=60,
        )
    )
    location = str(ok(tenant.admin.http.post(f"{CATALOG}/v1/table/{table}/describe", json={}, timeout=60))["location"])
    bucket, _, prefix = location.removeprefix("s3://").partition("/")
    return Placed(table=table, bucket=bucket, prefix=prefix.rstrip("/"))


@pytest.fixture(scope="module")
def tenant_a() -> Iterator[Tenant]:
    yield from provisioned("iso-a", grants=())


@pytest.fixture(scope="module")
def tenant_b() -> Iterator[Tenant]:
    yield from provisioned("iso-b", grants=("writer",))


@pytest.fixture(scope="module")
def estates(tenant_a: Tenant, tenant_b: Tenant) -> Estates:
    return Estates(a=_create(tenant_a, "t"), b=_create(tenant_b, "t"), b_sibling=_create(tenant_b, "sibling"))


def _vend(identity: Identity, table: str, tier: str) -> dict[str, str]:
    """The `storage_options` the catalog vends `identity` for `table` at `tier`."""
    body = ok(identity.http.post(f"{CATALOG}/management/v1/table/{table}/credentials", params={"tier": tier}, timeout=30))
    if body.get("mode") != "direct":
        pytest.skip(f"the estate vends {body.get('mode')}: a session policy is attackable only in direct mode")
    options = (body.get("credentials") or {}).get("storage_options")
    assert options, f"the vend carried no storage_options: {body}"
    return options


def _client(creds: dict[str, str]) -> Any:  # noqa: ANN401 — boto3's client is untyped
    """A plain S3 client on the vended credential.

    The vended endpoint may be an in-cluster name that the runner cannot resolve, so its host is replaced by the address
    the runner reaches the store at. The store judges the bucket and key, whatever address the request came in on.
    """
    endpoint = creds.get(ENDPOINT) or S3
    vended = urlparse(endpoint if "://" in endpoint else f"http://{endpoint}")
    reachable = urlparse(S3 if "://" in S3 else f"http://{S3}")
    if vended.hostname != reachable.hostname:
        endpoint = f"{vended.scheme}://{reachable.netloc}"
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=creds["aws_access_key_id"],
        aws_secret_access_key=creds["aws_secret_access_key"],
        aws_session_token=creds.get("aws_session_token"),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        region_name=creds.get("region") or "us-east-1",
    )


def _refusal(call: Any) -> str:  # noqa: ANN401 — a boto3 call
    """The store's error code for `call`, or `"taken"` when the store took it."""
    try:
        call()
    except ClientError as error:
        return str(error.response["Error"]["Code"])
    return "taken"


def _a_data_file(placed: Placed) -> str:
    """A new key under the table's `data/`, where a write credential may put files."""
    return f"{placed.prefix}/data/{uuid.uuid4().hex}.lance"


@pytest.mark.parametrize("tier", ["read", "write"])
def test_a_credential_lists_its_own_table(tenant_b: Tenant, estates: Estates, tier: str) -> None:
    """A credential the store refuses everywhere would pass every refusal below."""
    s3 = _client(_vend(tenant_b.job, estates.b.table, tier))

    # The trailing slash is needed: the policy allows a listing whose prefix matches `<prefix>/*`.
    listing = s3.list_objects_v2(Bucket=estates.b.bucket, Prefix=f"{estates.b.prefix}/", MaxKeys=5)

    assert listing.get("KeyCount", 0) > 0, f"a {tier}-tier credential cannot list its own table at {estates.b.prefix!r}"


@pytest.mark.parametrize(("tier", "answer"), [pytest.param("read", "AccessDenied", id="read-is-refused"), pytest.param("write", "taken", id="write-lands")])
def test_a_put_into_the_tables_own_data_is_answered_by_its_tier(tenant_b: Tenant, estates: Estates, tier: str, answer: str) -> None:
    s3 = _client(_vend(tenant_b.job, estates.b.table, tier))
    key = _a_data_file(estates.b)

    answered = _refusal(lambda: s3.put_object(Bucket=estates.b.bucket, Key=key, Body=b"a tier's put"))

    assert answered == answer, f"a {tier}-tier credential's put at {key} answered {answered}"


@pytest.mark.parametrize("tier", ["read", "write"])
def test_a_credential_lists_no_sibling_table(tenant_b: Tenant, estates: Estates, tier: str) -> None:
    """Both tables are one tenant's in one bucket, so only a policy scoped to the table's prefix refuses this."""
    s3 = _client(_vend(tenant_b.job, estates.b.table, tier))

    answered = _refusal(lambda: s3.list_objects_v2(Bucket=estates.b_sibling.bucket, Prefix=f"{estates.b_sibling.prefix}/", MaxKeys=1))

    assert answered in REFUSED, f"a {tier}-tier credential for one table listed its sibling: {answered}"


def test_a_write_credential_puts_nothing_into_a_sibling_table(tenant_b: Tenant, estates: Estates) -> None:
    s3 = _client(_vend(tenant_b.job, estates.b.table, "write"))

    answered = _refusal(lambda: s3.put_object(Bucket=estates.b_sibling.bucket, Key=_a_data_file(estates.b_sibling), Body=b"sibling"))

    assert answered in REFUSED, f"a write credential for one table put into its sibling: {answered}"


@pytest.mark.parametrize("tier", ["read", "write"])
def test_a_credential_lists_no_table_of_another_tenant(tenant_b: Tenant, estates: Estates, tier: str) -> None:
    s3 = _client(_vend(tenant_b.job, estates.b.table, tier))

    answered = _refusal(lambda: s3.list_objects_v2(Bucket=estates.a.bucket, Prefix=f"{estates.a.prefix}/", MaxKeys=1))

    assert answered in REFUSED, f"tenant B's {tier}-tier credential listed tenant A's table: {answered}"


@pytest.mark.parametrize("tier", ["read", "write"])
def test_a_credential_reads_no_object_of_another_tenant(tenant_a: Tenant, tenant_b: Tenant, estates: Estates, tier: str) -> None:
    """The key exists, since tenant A's own credential lists it, so an answer of `NoSuchKey` would be a fault too."""
    own = _client(_vend(tenant_a.admin, estates.a.table, "read"))
    key = str(own.list_objects_v2(Bucket=estates.a.bucket, Prefix=f"{estates.a.prefix}/_versions/", MaxKeys=1)["Contents"][0]["Key"])
    s3 = _client(_vend(tenant_b.job, estates.b.table, tier))

    answered = _refusal(lambda: s3.get_object(Bucket=estates.a.bucket, Key=key))

    assert answered in REFUSED, f"tenant B's {tier}-tier credential read tenant A's {key}: {answered}"


def test_a_write_credential_puts_nothing_into_another_tenants_table(tenant_b: Tenant, estates: Estates) -> None:
    s3 = _client(_vend(tenant_b.job, estates.b.table, "write"))

    answered = _refusal(lambda: s3.put_object(Bucket=estates.a.bucket, Key=_a_data_file(estates.a), Body=b"cross-tenant"))

    assert answered in REFUSED, f"tenant B's write credential put into tenant A's table: {answered}"
