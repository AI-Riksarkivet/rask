"""A warehouse takes a standing bucket only on that warehouse's mark, the bucket tag `rask.warehouse`.

An unmarked bucket is taken over only by a create naming `adopt_bucket` from a holder of the estate's `can_adopt_bucket`.
A bucket marked for another warehouse is refused even then.
"""

from secrets import token_hex
from typing import Any

import boto3

from catalog.services.warehouses import BUCKET_MARK
from tests import seeding
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import GovernedCatalog
from tests.postgres_server import PostgresDatabase


def _store(moto_url: str) -> Any:  # noqa: ANN401 — boto3's client is untyped
    return boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")


def _mark(store: Any, bucket: str) -> str | None:  # noqa: ANN401 — boto3's client is untyped
    try:
        tags = store.get_bucket_tagging(Bucket=bucket)["TagSet"]
    except store.exceptions.ClientError:
        return None
    return {tag["Key"]: tag["Value"] for tag in tags}.get(BUCKET_MARK)


def test_a_bucket_standing_unmarked_or_marked_for_another_is_taken_only_by_the_estates_adoption(
    administered: tuple[GovernedCatalog, ControlEmitterDouble], catalog_database: PostgresDatabase, moto_url: str
) -> None:
    catalog, _ = administered
    store = _store(moto_url)
    assert catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer("root")).status_code == 200
    catalog.store.write((catalog.person("alice"), "admin", "project:acme"))
    found, foreign = f"found-{token_hex(4)}", f"foreign-{token_hex(4)}"
    store.create_bucket(Bucket=found)
    store.put_object(Bucket=found, Key="kept", Body=b"x")
    store.create_bucket(Bucket=foreign)
    store.put_bucket_tagging(Bucket=foreign, Tagging={"TagSet": [{"Key": BUCKET_MARK, "Value": "elsewhere"}]})

    def create(caller: str, warehouse: str, bucket: str, **asked: bool) -> tuple[int, int | None]:
        answer = catalog.client.post(
            "/management/v1/warehouses", json={"id": warehouse, "project": "acme", "bucket": bucket, **asked}, headers=catalog.bearer(caller)
        )
        return answer.status_code, answer.json().get("code")

    unmarked = create("alice", "wh-found", found)
    not_hers = create("alice", "wh-found", found, adopt_bucket=True)
    another = create("root", "wh-foreign", foreign, adopt_bucket=True)
    refused = (seeding.read_warehouse(catalog_database.url, "wh-found"), seeding.read_warehouse(catalog_database.url, "wh-foreign"), _mark(store, found))
    adopted = create("root", "wh-found", found, adopt_bucket=True)
    made = create("alice", "wh-made", f"made-{token_hex(4)}")

    assert (unmarked, not_hers, another, refused) == ((409, 2), (403, 15), (409, 2), (None, None, None))
    assert (adopted, _mark(store, found), _mark(store, foreign)) == ((200, None), "wh-found", "elsewhere")
    assert "kept" in [held["Key"] for held in store.list_objects_v2(Bucket=found)["Contents"]]
    assert made == (200, None)
