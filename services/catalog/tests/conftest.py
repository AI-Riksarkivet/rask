"""Shared fixtures for the catalog member's own suite."""

import json
import sys
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import boto3
import lance
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from moto.server import ThreadedMotoServer
from pydantic import BaseModel

from catalog.api.dependencies import get_control_emitter
from catalog.services.erasure import ErasureReport, ref_heads
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import GovernedCatalog, governed_catalog_app
from tests.moto_iam import iam_enforced
from tests.postgres_server import PostgresDatabase


# THIS DIRECTORY, IMPORTABLE, so a plain helper module beside the suite (`tables_by_name`) resolves for a single file as
# for the whole directory: under `--import-mode=importlib` nothing else puts it on the path, and a conftest is loaded
# before collection begins. The repository root too, so a helper the root suites keep (`tests/integration/store_requests`)
# resolves under the one name those suites import it by, `tests.integration.store_requests`, whatever was collected first.
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(1, str(Path(__file__).parents[3]))

#: The account moto files every role and session under.
ACCOUNT = "123456789012"


@pytest.fixture(autouse=True)
def _catalog_database(catalog_database: PostgresDatabase) -> PostgresDatabase:
    """Every catalog app this suite builds opens a database of the test's own (`tests.postgres_fixtures.catalog_database`)."""
    return catalog_database


class Key(BaseModel):
    """One IAM user's access key pair on the moto server."""

    aws_access_key_id: str
    aws_secret_access_key: str


class TwoStores(BaseModel):
    """A moto server holding an estate bucket and a second one, where a key or a role reaches only the buckets it is allowed."""

    url: str
    estate_bucket: str
    second_bucket: str
    #: Allowed the estate bucket alone.
    estate: Key
    #: May call IAM once enforcement is on, which the users' own keys may not: issues and revokes their keys.
    admin: Key

    def iam(self) -> Any:  # noqa: ANN401 — a boto3 IAM client
        """An IAM client signed with the admin key."""
        return boto3.client(
            "iam",
            endpoint_url=self.url,
            aws_access_key_id=self.admin.aws_access_key_id,
            aws_secret_access_key=self.admin.aws_secret_access_key,
            region_name="us-east-1",
        )

    @property
    def second_base(self) -> str:
        """An approved data base in the second bucket, which the catalog's role reaches as it reaches the estate's."""
        return f"s3://{self.second_bucket}/data"

    @property
    def plain_base(self) -> str:
        """An approved data base in the estate bucket."""
        return f"s3://{self.estate_bucket}/shared-data"

    def role_on(self, *buckets: str) -> str:
        """A new role allowed ``buckets``, the one a catalog's token is exchanged for; per call, so no session is another's."""
        name = f"catalog-{uuid.uuid4().hex[:12]}"
        iam = self.iam()
        iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": []}))
        resources = [arn for bucket in buckets for arn in (f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*")]
        iam.put_role_policy(
            RoleName=name,
            PolicyName="its-buckets",
            PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": ["s3:*"], "Resource": resources}]}),
        )
        return f"arn:aws:iam::{ACCOUNT}:role/{name}"


def _user_on(iam: Any, user: str, bucket: str) -> Key:  # noqa: ANN401 — a boto3 IAM client
    iam.create_user(UserName=user)
    iam.put_user_policy(
        UserName=user,
        PolicyName=f"{bucket}-only",
        PolicyDocument=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [{"Effect": "Allow", "Action": ["s3:*"], "Resource": [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"]}],
            }
        ),
    )
    key = iam.create_access_key(UserName=user)["AccessKey"]
    return Key(aws_access_key_id=key["AccessKeyId"], aws_secret_access_key=key["SecretAccessKey"])


def _admin(iam: Any, user: str) -> Key:  # noqa: ANN401 — a boto3 IAM client
    iam.create_user(UserName=user)
    iam.put_user_policy(
        UserName=user,
        PolicyName="iam-admin",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": ["iam:*"], "Resource": ["*"]}]}),
    )
    key = iam.create_access_key(UserName=user)["AccessKey"]
    return Key(aws_access_key_id=key["AccessKeyId"], aws_secret_access_key=key["SecretAccessKey"])


@pytest.fixture(scope="module")
def two_stores() -> Iterator[TwoStores]:
    """Two buckets under two identities, so a read under the wrong key is REFUSED rather than served.

    IAM is enforced once the users exist (:func:`tests.moto_iam.iam_enforced`, which says what moto checks then). The
    access key id decides whose policy answers, which is the identity the claims below are about.

    Names are per instance because moto's backends are process-global: a second server in the same
    worker (another module, or this one set up again under xdist) sees the first one's users and buckets.
    """
    suffix = uuid.uuid4().hex[:10]
    server = ThreadedMotoServer(port=0)
    server.start()
    host, port = server.get_host_and_port()
    url = f"http://{host}:{port}"
    s3 = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    iam = boto3.client("iam", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    estate_bucket, second_bucket = f"estate-{suffix}", f"second-{suffix}"
    for bucket in (estate_bucket, second_bucket):
        s3.create_bucket(Bucket=bucket)
    stores = TwoStores(
        url=url,
        estate_bucket=estate_bucket,
        second_bucket=second_bucket,
        estate=_user_on(iam, f"estate-{suffix}", estate_bucket),
        admin=_admin(iam, f"admin-{suffix}"),
    )
    with iam_enforced():
        yield stores
    server.stop()


@pytest.fixture
def second_base(two_stores: TwoStores) -> str:
    """The data base ``two_store_catalog`` approves and references to the second store's key."""
    return two_stores.second_base


@pytest.fixture
def plain_base(two_stores: TwoStores) -> str:
    """The approved data base ``two_store_catalog`` reads with the estate's own key."""
    return two_stores.plain_base


@pytest.fixture
def two_store_catalog(two_stores: TwoStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The real catalog app on a session under a role allowed both buckets, with a data base approved in each.

    The catalog's projected token is exchanged on moto's STS for a session under that role, as the deployed catalog's is
    for the canned policy its subject names (ADR 0170): a data base is its tables' storage, reached under the catalog's
    own identity ([[LH-286]]). Vending is ``web_identity``, so the lifespan builds the deployed ``WebIdentityVendor`` with
    the deployed allowlist; a test that vends replaces only its ``_exchange``, the call that would reach the store.
    """
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{two_stores.estate_bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{two_stores.estate_bucket}",
        "LANCE_S3_ENDPOINT": two_stores.url,
        "LANCE_S3_WEB_IDENTITY_TOKEN_FILE": str(token),
        "LANCE_S3_STS_ENDPOINT": two_stores.url,
        "LANCE_S3_ASSUME_ROLE_ARN": two_stores.role_on(two_stores.estate_bucket, two_stores.second_bucket),
        "LANCE_MULTIBASE_DATA_BASES": f"{two_stores.second_base},{two_stores.plain_base}",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_VENDING_MODE": "web_identity",
        "RASK_OIDC_ENABLED": "false",
        "RASK_FGA_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("LANCE_S3_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("LANCE_S3_SECRET_ACCESS_KEY", raising=False)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        assert client.post("/v1/namespace/lance_catalog$mb/create", json={}).status_code in {200, 409}
        yield client
    app.dependency_overrides.clear()
    get_settings.cache_clear()


class ErasureJob:
    """A bring-your-own erasure job's three steps, pylance straight on a local table's files ([[LH-493]], ADR 0163).

    What the catalog's verification judges: on each ref, the subject's rows deleted by row id ([[LH-281]]: the history
    then records ids, never the identifier), every fragment that held them compacted with deletions materialised, and
    every user index dropped, since no segment the job commits is taken as proof; the job rebuilds its indexes once the
    obligation is released. The commit path a deployed job takes, through ``version/create``, is the stock-client
    suite's claim; this one is the verification's.
    """

    def __init__(self, uri: str, predicate: str) -> None:
        self.uri = uri
        self.predicate = predicate

    def head(self, ref: str | None = None) -> Any:  # noqa: ANN401 — a lance.LanceDataset
        dataset = lance.dataset(self.uri)
        return dataset if ref is None else dataset.checkout_version((ref, None))

    def delete(self, ref: str | None = None) -> None:
        head = self.head(ref)
        ids = head.to_table(columns=[], filter=self.predicate, with_row_id=True).column("_rowid").to_pylist()
        if ids:
            head.delete(f"_rowid IN ({', '.join(str(row_id) for row_id in ids)})")

    def compact(self, ref: str | None = None) -> None:
        self.head(ref).optimize.compact_files(materialize_deletions_threshold=0.0)

    def drop_indices(self, ref: str | None = None) -> None:
        for name in self._user_indices(ref):
            self.head(ref).drop_index(name)

    def rebuild_indices(self, ref: str | None = None) -> None:
        """What the job does after the release, and what no verification takes as proof before it."""
        head = self.head(ref)
        for index in head.describe_indices():
            if not str(index.name).startswith("__"):
                (column,) = index.field_names
                head.create_scalar_index(column, index_type=str(index.index_type).upper(), name=index.name, replace=True)

    def run(self) -> None:
        """Every step on every ref: each branch, then main."""
        for ref in [*lance.dataset(self.uri).branches.list(), None]:
            self.delete(ref)
            self.compact(ref)
            self.drop_indices(ref)

    def _user_indices(self, ref: str | None) -> list[str]:
        return sorted(str(index.name) for index in self.head(ref).describe_indices() if not str(index.name).startswith("__"))


@pytest.fixture
def erasure_job() -> type[ErasureJob]:
    """The job's stand-in, constructed per table: ``erasure_job(uri, predicate).run()``."""
    return ErasureJob


@pytest.fixture
def erasure_predicate() -> str:
    """The predicate ``erase`` erases by: the erasure rig's subject, unless a module overrides it."""
    from erasure_rig import PREDICATE

    return PREDICATE


@pytest.fixture
def erase(erasure_job: type[ErasureJob], erasure_predicate: str) -> Callable[..., ErasureReport]:
    """The job rewrites every ref, then the catalog verifies the heads the obligation recorded before it ran."""
    from erasure_rig import NOW, verify_heads

    def _erase(uri: str, retention: timedelta = NOW) -> ErasureReport:
        recorded = ref_heads(lance.dataset(uri))
        erasure_job(uri, erasure_predicate).run()
        return verify_heads(uri, erasure_predicate, retention=retention, trusted=recorded)

    return _erase


@pytest.fixture
def governed_catalog(  # noqa: PLR0913 — the root conftest's fixtures
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> Iterator[GovernedCatalog]:
    """The catalog on a real ``dir`` namespace, signed-in callers only, each decision OpenFGA's on a store of this test's own;
    a tenant warehouse is served from its bucket on a moto server (`GovernedCatalog.serve_warehouse`)."""
    with governed_catalog_app(openfga_store, dex_issuer, tmp_path, monkeypatch, database_url=catalog_database.url, LANCE_S3_ENDPOINT=moto_url) as catalog:
        yield catalog


@pytest.fixture
def administered(governed_catalog: GovernedCatalog) -> tuple[GovernedCatalog, ControlEmitterDouble]:
    """The governed catalog with ``root`` its estate admin, as the catalog's declaration grants it, and every control event
    it announces kept by a double rather than published."""
    recorder = ControlEmitterDouble()
    app = governed_catalog.client.app
    assert isinstance(app, FastAPI)
    app.dependency_overrides[get_control_emitter] = lambda: recorder
    governed_catalog.store.write((governed_catalog.person("root"), "admin", "estate:rask"))
    return governed_catalog, recorder
