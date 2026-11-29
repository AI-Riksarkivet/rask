"""The drift report reads the trash registry through the registries' one listing
(`lakehouse.records.record_store.read_listing`), on a real S3 store: a record deleted between the listing that names it
and its read is no record and leaves the scan whole, a read the store does not answer leaves the registry unread, and
a record that is no JSON leaves the scan incomplete. Each of the last two blocks the purge the report gates
(`purge.report_is_clean`); the first must not, since a trash record purged or undropped mid-scan is the estate working.
The report reads the project and warehouse registries from the catalog's database, on the loop maintenance's pool runs
on.
"""

import json
import uuid

import boto3
from pydantic import SecretStr
from tests.integration.store_requests import StoreRequest, counted
from tests.postgres_fixtures import OpenedPool

from lakehouse.records import trash
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from maintenance.services import reconcile
from maintenance.services.reconcile import IncompleteScan, Sources


#: The uuid each dropped table is kept under, by the last segment of its name.
_UUIDS = {name: str(uuid.uuid5(uuid.NAMESPACE_URL, name)) for name in ("a", "b", "c")}


def _control_root(moto_url: str, **records: bytes) -> str:
    """A bucket of its own holding one trash record per name, each with the body given; answers its control root."""
    bucket = f"registry-{uuid.uuid4().hex[:8]}"
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    s3.create_bucket(Bucket=bucket)
    for name, body in records.items():
        s3.put_object(Bucket=bucket, Key=trash.key(_UUIDS[name]), Body=body)
    return f"s3://{bucket}"


def _dropped(name: str) -> bytes:
    return json.dumps({"kind": "table", "id": f"lance_catalog$db${name}", "uuid": _UUIDS[name], "location": f"s3://lake/{name}"}).encode()


def _options(store_url: str) -> StorageOptions:
    return lance_storage_options(store_url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")


def _reads_b(request: StoreRequest) -> bool:
    """Whether a request reads the record ``b``: its HEAD or its GET, never the listing that names it."""
    return request.method in ("HEAD", "GET") and request.path.endswith(f"/{trash.key(_UUIDS['b'])}")


def _loaded(control_root: str, options: StorageOptions, maintenance: OpenedPool) -> Sources:
    """The report's sources, loaded on the loop maintenance's pool runs on, as the worker loads them."""
    return maintenance.run(
        reconcile.load_sources, grants=None, control_root=control_root, namespace_root=control_root, storage_options=options, bucket_client=None
    )


def _trashed(sources: Sources) -> list[str] | None:
    return None if sources.trash is None else sorted(record.id for record in sources.trash)


def test_a_record_deleted_after_the_listing_named_it_leaves_the_scan_whole(moto_url: str, opened_maintenance_pool: OpenedPool) -> None:
    control_root = _control_root(moto_url, a=_dropped("a"), b=_dropped("b"), c=_dropped("c"))

    with counted(moto_url) as store, store.answering_absent(_reads_b):
        sources = _loaded(control_root, _options(store.url), opened_maintenance_pool)

    assert (_trashed(sources), sources.trash_error, sources.incomplete) == (["lance_catalog$db$a", "lance_catalog$db$c"], None, [])


def test_a_record_the_store_does_not_answer_leaves_the_registry_unread(moto_url: str, opened_maintenance_pool: OpenedPool) -> None:
    control_root = _control_root(moto_url, a=_dropped("a"), b=_dropped("b"), c=_dropped("c"))

    with counted(moto_url) as store, store.answering_unavailable(_reads_b):
        sources = _loaded(control_root, _options(store.url), opened_maintenance_pool)

    assert _trashed(sources) is None
    assert (sources.trash_error or "").startswith("registry:trash: OSError")


def test_a_record_that_is_no_json_leaves_the_scan_incomplete(moto_url: str, opened_maintenance_pool: OpenedPool) -> None:
    control_root = _control_root(moto_url, a=_dropped("a"), b=b"{not json", c=_dropped("c"))

    sources = _loaded(control_root, _options(moto_url), opened_maintenance_pool)

    unread = IncompleteScan(source="registry:trash", reason=f"{control_root.removeprefix('s3://')}/{trash.key(_UUIDS['b'])} cannot be read as a record")
    assert (_trashed(sources), sources.trash_error, sources.incomplete) == (["lance_catalog$db$a", "lance_catalog$db$c"], None, [unread])
