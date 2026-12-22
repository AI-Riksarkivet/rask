"""Write and read an object and a Lance table on a real S3 store, through the lakehouse's storage code.

`make smoke-rustfs` runs it on a RustFS of its own. By hand, on any S3 endpoint:

    RASK_S3_ENDPOINT_URL=http://localhost:9000 \
    AWS_ACCESS_KEY_ID=rustfsadmin AWS_SECRET_ACCESS_KEY=rustfsadmin \
    RASK_S3_INSECURE=1 uv run python scripts/smoke_rustfs.py
"""

import os
import sys
import uuid
from collections.abc import Callable

import lance
import pyarrow as pa
from botocore.exceptions import ClientError
from dotenv import load_dotenv
from pydantic import SecretStr

from lakehouse.storage.client import DEFAULT_REGION, S3EnvSettings, configured_endpoint, s3_client
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.endpoint_scheme import allow_http_for


def _check(label: str, fn: Callable[[], object]) -> bool:
    try:
        fn()
        print(f"  PASS  {label}", flush=True)
        return True
    except Exception as e:  # noqa: BLE001 - any failure is the check's FAIL line
        print(f"  FAIL  {label}: {type(e).__name__}: {str(e)[:240]}", flush=True)
        return False


def main() -> int:
    load_dotenv()
    endpoint = configured_endpoint()
    print(f"endpoint: {endpoint}", flush=True)
    print(f"creds set: {bool(os.getenv('AWS_ACCESS_KEY_ID') and os.getenv('AWS_SECRET_ACCESS_KEY'))}", flush=True)
    if not endpoint:
        print("RASK_S3_ENDPOINT_URL not set — point it at an S3 endpoint (`make smoke-rustfs` runs this against RustFS).", flush=True)
        return 2

    bucket = os.getenv("RASK_SMOKE_BUCKET", "rask-rustfs-smoke")
    key = f"smoke/{uuid.uuid4().hex}.txt"
    body = b"hello rustfs from rask storage"
    ok = True

    print("\n== boto3 path (lakehouse.storage.client.s3_client) ==", flush=True)
    pair = S3KeyPair(access_key_id=os.environ["AWS_ACCESS_KEY_ID"], secret_access_key=SecretStr(os.environ["AWS_SECRET_ACCESS_KEY"]))
    ok &= _round_trip_an_object_through_boto3(pair, bucket=bucket, key=key, body=body)

    ok &= _create_and_read_a_lance_table(endpoint, pair, bucket)

    print("\n" + ("ALL PASS — rustfs works with rask storage." if ok else "FAILURES above (see ^)."), flush=True)
    return 0 if ok else 1


def _round_trip_an_object_through_boto3(pair: S3KeyPair, *, bucket: str, key: str, body: bytes) -> bool:
    """Write, read and delete one object, and return whether every check passed."""
    c = s3_client(key_pair=pair)

    def ensure_bucket() -> None:
        try:
            c.head_bucket(Bucket=bucket)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in ("404", "NoSuchBucket", "NotFound"):
                raise
            c.create_bucket(Bucket=bucket)

    def list_has_key() -> None:
        resp = c.list_objects_v2(Bucket=bucket, Prefix="smoke/")
        keys = [o["Key"] for o in resp.get("Contents", [])]
        assert key in keys, f"{key!r} not in {keys}"

    def get_roundtrips() -> None:
        got = c.get_object(Bucket=bucket, Key=key)["Body"].read()
        assert got == body, f"body mismatch: {got!r}"

    ok = _check("create/ensure bucket", ensure_bucket)
    ok &= _check("put_object", lambda: c.put_object(Bucket=bucket, Key=key, Body=body))
    ok &= _check("list_objects_v2 sees the key", list_has_key)
    ok &= _check("get_object round-trips bytes", get_roundtrips)
    ok &= _check("head_object", lambda: c.head_object(Bucket=bucket, Key=key))
    ok &= _check("delete_object", lambda: c.delete_object(Bucket=bucket, Key=key))
    return ok


def _create_and_read_a_lance_table(endpoint: str, pair: S3KeyPair, bucket: str) -> bool:
    """Create a table in the format the catalog creates, read it back, and return whether that passed."""
    print("\n== Lance path (s3:// — the catalog's data plane) ==", flush=True)
    storage_opts = {
        "aws_endpoint": endpoint,
        "aws_access_key_id": pair.access_key_id,
        "aws_secret_access_key": pair.secret_access_key.get_secret_value(),
        "aws_region": DEFAULT_REGION,
        "aws_virtual_hosted_style_request": "false",
        "allow_http": allow_http_for(endpoint),
    }
    if S3EnvSettings().insecure:
        storage_opts["allow_invalid_certificates"] = "true"
    # A new path each run, since stable row ids can only be turned on at create.
    uri = f"s3://{bucket}/lance-smoke/{uuid.uuid4().hex}"

    def lance_roundtrips() -> None:
        table = pa.table({"id": [1, 2], "text": ["rustfs", "ok"]})
        lance.write_dataset(table, uri, mode="create", storage_options=storage_opts, data_storage_version="2.2", enable_stable_row_ids=True)
        ds = lance.dataset(uri, storage_options=storage_opts)
        read = (ds.count_rows(), ds.data_storage_version, ds.has_stable_row_ids)
        assert read == (2, "2.2", True), f"expected 2 rows at file version 2.2 with stable row ids, read {read}"

    return _check("pylance create + read over s3://", lance_roundtrips)


if __name__ == "__main__":
    sys.exit(main())
