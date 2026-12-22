"""Maintenance's own store identity reads every table's history, no table's rows, and writes nothing.

A warehouse's bucket is made while the estate runs, under a name its admin picks, so the policy must reach a bucket the
render has never heard of. Maintenance deletes only under a credential the catalog vends it for one table or one trash
record, so a compromised pod can defeat no erasure and no hold.
"""

import json
from fnmatch import fnmatchcase

import pytest
import yaml
from chart_yaml import FAST_LOADER

from tests.chart.test_invariants import _helm_template


#: A warehouse's bucket, made at runtime: a name the render does not hold and that follows no pattern.
RUNTIME_BUCKET = "acme-bucket"
CONTROL_BUCKET = "lance-catalog"

_BUCKET_ACTIONS = frozenset(
    {"s3:ListBucket", "s3:ListBucketVersions", "s3:GetBucketLocation", "s3:GetBucketNotification", "s3:ListAllMyBuckets", "s3:DeleteBucket"}
)


def _policy(rendered: str, name: str) -> dict:
    """The policy `<release>-object-store-identities` declares for the `name` identity, parsed."""
    [identities] = [
        doc["data"]
        for doc in yaml.load_all(rendered, Loader=FAST_LOADER)
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"].endswith("-object-store-identities")
    ]
    [document] = [body for key, body in identities.items() if key.endswith(f"-sa-{name}.json")]
    return json.loads(document)


def _matches(pattern: str, value: str) -> bool:
    return fnmatchcase(value, pattern)


def _statement_applies(stmt: dict, *, action: str, arn: str) -> bool:
    actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
    if not any(_matches(a, action) for a in actions):
        return False
    resources = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
    if not any(_matches(r, arn) for r in resources):
        return False
    # A condition this passed over would read the statement as wider than the store does.
    assert "Condition" not in stmt, f"this evaluator reads no Condition: {stmt}"
    return True


def allowed(policy: dict, *, action: str, bucket: str, key: str = "") -> bool:
    """IAM evaluation, cut to what these policies use: an explicit Deny wins, else an Allow must match."""
    arn = f"arn:aws:s3:::{bucket}" if action in _BUCKET_ACTIONS else f"arn:aws:s3:::{bucket}/{key}"
    statements = policy["Statement"]
    if any(s["Effect"] == "Deny" and _statement_applies(s, action=action, arn=arn) for s in statements):
        return False
    return any(s["Effect"] == "Allow" and _statement_applies(s, action=action, arn=arn) for s in statements)


@pytest.fixture(scope="module")
def maintenance() -> dict:
    return _policy(_helm_template(), "maintenance")


def test_the_catalog_may_empty_a_runtime_warehouses_bucket_that_keeps_versions() -> None:
    """A warehouse delete with purge lists and deletes every version, each its own IAM action, and then the bucket."""
    catalog = _policy(_helm_template(), "catalog")

    purge = ("s3:ListBucketVersions", "s3:DeleteObjectVersion", "s3:DeleteBucket")
    refused = [action for action in purge if not allowed(catalog, action=action, bucket=RUNTIME_BUCKET, key="medallion/data/0-a.lance")]
    assert refused == []


@pytest.mark.parametrize(
    ("action", "bucket", "key", "granted"),
    [
        pytest.param("s3:ListBucket", RUNTIME_BUCKET, "", True, id="lists-a-runtime-warehouse"),
        pytest.param("s3:ListAllMyBuckets", RUNTIME_BUCKET, "", True, id="lists-the-accounts-buckets"),
        pytest.param("s3:GetBucketNotification", RUNTIME_BUCKET, "", True, id="reads-a-runtime-warehouses-event-configuration"),
        pytest.param("s3:GetObject", RUNTIME_BUCKET, "medallion/_versions/1.manifest", True, id="reads-a-runtime-warehouse"),
        pytest.param("s3:GetObject", RUNTIME_BUCKET, "medallion/_refs/tags/t.json", True, id="reads-a-tag"),
        pytest.param("s3:GetObject", RUNTIME_BUCKET, "__manifest/data/0-a.lance", True, id="reads-a-roots-index"),
        # pyarrow asks whether a directory is there by a HEAD of its bare key before it lists it.
        pytest.param("s3:GetObject", RUNTIME_BUCKET, "medallion/_versions", True, id="probes-a-dataset-root"),
        # A distributed write's staged output is no table's history until its merge commits it.
        pytest.param("s3:GetObject", CONTROL_BUCKET, "_staging/write-7/part.json", False, id="reads-no-staged-write"),
        pytest.param("s3:GetObject", RUNTIME_BUCKET, "medallion/data/0-a.lance", False, id="reads-no-data-file"),
        # A grant's `*` spans `/`, so each history grant ends in its file's suffix: a writer may name a data directory
        # `_versions`.
        pytest.param("s3:GetObject", RUNTIME_BUCKET, "base/_versions/data/0-a.lance", False, id="reads-no-data-file-under-a-directory-named-for-history"),
        pytest.param("s3:GetObject", RUNTIME_BUCKET, "medallion/_indices/u/page_lookup.lance", False, id="reads-no-index-file"),
        pytest.param("s3:GetObject", CONTROL_BUCKET, "_backups/pg/openfga.dump", False, id="reads-no-backup"),
        # Its own records are rows of the catalog's database.
        pytest.param("s3:PutObject", CONTROL_BUCKET, "maintenance/table-x.json", False, id="writes-nothing-of-its-own"),
        pytest.param("s3:DeleteObject", RUNTIME_BUCKET, "medallion/_versions/1.manifest", False, id="deletes-no-version"),
        pytest.param("s3:PutObject", RUNTIME_BUCKET, "medallion/_refs/tags/t.json", False, id="writes-no-ref"),
        pytest.param("s3:PutObject", CONTROL_BUCKET, "_history_fences/table-x.json", False, id="holds-no-fence"),
    ],
)
def test_maintenance_reads_the_estate_and_writes_nothing_of_its_own(maintenance: dict, action: str, bucket: str, key: str, granted: bool) -> None:
    assert allowed(maintenance, action=action, bucket=bucket, key=key) is granted
