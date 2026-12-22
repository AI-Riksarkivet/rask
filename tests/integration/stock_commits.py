"""Commits a declared table's first version as a stock client does, through `version/create`."""

import uuid

import lance
import pyarrow as pa
from fastapi.testclient import TestClient
from httpx2 import Response

from catalog.core.config import get_settings
from lakehouse.storage.client import S3Client


def commit_first_version(client: TestClient, s3: S3Client, table: str, rows: pa.Table) -> Response:
    """The catalog's answer to a first version holding `rows`, put under the location of the declared `table`."""
    location = client.post(f"/v1/table/{table}/describe", json={}).json()["location"]
    bucket, _, prefix = location.removeprefix("s3://").partition("/")
    written = f"stock-{uuid.uuid4().hex[:8]}"
    options = get_settings().storage_options().in_clear()
    lance.write_dataset(rows, f"s3://{bucket}/{written}", storage_options=options, data_storage_version="2.2", enable_stable_row_ids=True)
    staged = ""
    for key in [entry["Key"] for entry in s3.list_objects_v2(Bucket=bucket, Prefix=f"{written}/")["Contents"]]:
        put = f"{prefix}/{key.removeprefix(f'{written}/')}"
        if put.endswith(".manifest"):
            put = staged = f"{put}-{uuid.uuid4()}"
        s3.copy_object(Bucket=bucket, Key=put, CopySource={"Bucket": bucket, "Key": key})
    return client.post(f"/v1/table/{table}/version/create", json={"version": 1, "manifest_path": staged})
