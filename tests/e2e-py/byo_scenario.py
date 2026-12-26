"""A user's pipeline, run from outside the cluster against a deployed estate with a stock client.

`drive` seeds a raw table, follows the commit feed to that write, derives a cleaned table from it, tags the version it
vetted and commits on a branch. It runs once per session, and every module that asserts on the scenario reads the
`ScenarioRun` it returns.
"""

import json
import os
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import boto3
import lance
import lance_namespace
import pyarrow as pa
import requests
import tenants
from botocore.config import Config
from commit_feed import follow, head, lance_facet, page
from credentials import Credential, credential
from principals import DEX_CLIENT, DEX_SCOPE, principal_of
from pydantic import BaseModel, Field

from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.storage.options import ENDPOINT


CATALOG = os.environ.get("LANCE_E2E_CATALOG_URL", "").rstrip("/")
DEX = os.environ.get("LANCE_E2E_DEX", "").rstrip("/")
DEX_SECRET = credential(Credential.DEX_SECRET, "lance-catalog-secret")
ADMIN_USER = os.environ.get("LANCE_E2E_USER", "alice@example.com")
PIPELINE_USER = os.environ.get("LANCE_E2E_PIPELINE_USER", "publisher@rask.internal")
#: Not bob, whom `test_the_catalog_is_correct.py` makes another tenant's admin and who must hold nothing in this one.
CONSUMER_USER = os.environ.get("LANCE_E2E_CONSUMER_USER", "dave@example.com")
#: The tag the pipeline marks its vetted version with. The name means nothing to the catalog.
READY_TAG = "stable"
#: How long a committed write may take to reach the commit feed.
SETTLE_SECONDS = float(os.environ.get("LANCE_E2E_SETTLE_SECONDS", "120"))
#: How long maintenance's pass over a table may take to follow a commit. The pass waits out
#: `maintenance.queue.commitPassDelaySeconds` (five minutes by default) before it is queued.
COMMIT_PASS_SECONDS = float(os.environ.get("LANCE_E2E_COMMIT_PASS_SECONDS", "600"))
#: The branch the pipeline cuts from cleaned and commits on.
STAGING = "staging"
#: Every request closes its connection. Through `kubectl port-forward` a client learns that the server closed an idle
#: connection only when its next request fails, and a failed POST must not be sent again.
CLOSE_EACH_REQUEST = "close"

#: Whether a deployed estate is named, and what to set when it is not.
LIVE = bool(CATALOG and DEX)
REQUIRES = "set LANCE_E2E_CATALOG_URL and LANCE_E2E_DEX (a deployed estate)"


def id_token(email: str) -> str:
    """A Dex id token for the user `email`.

    It lasts two hours, which a long session outlives, so whatever acts at a session's end signs in again.

    Raises:
        requests.RequestException: Dex did not answer, or refused the sign-in.
    """
    answer = requests.post(
        f"{DEX}/token",
        data={
            "grant_type": "password",
            "client_id": DEX_CLIENT,
            "client_secret": DEX_SECRET,
            "username": email,
            "password": "password",
            "scope": DEX_SCOPE,
        },
        timeout=20,
    )
    answer.raise_for_status()
    return str(answer.json()["id_token"])


def doors(bearer: str) -> requests.Session:
    """An HTTP session that presents `bearer`."""
    http = requests.Session()
    http.headers["authorization"] = f"Bearer {bearer}"
    http.headers["connection"] = CLOSE_EACH_REQUEST
    return http


class Identity:
    """One caller of the catalog: its bearer, and the principal by which grants name it."""

    def __init__(self, bearer: str) -> None:
        self.bearer = bearer
        self.principal = principal_of(CATALOG, bearer)
        self.http = doors(bearer)

    @classmethod
    def person(cls, email: str) -> Identity:
        """The Dex user `email`, signed in."""
        return cls(id_token(email))

    def namespace(self, **context: str) -> lance_namespace.LanceNamespace:
        """The stock namespace client, sending `context` as headers on every call."""
        headers = {f"headers.{name}": value for name, value in context.items()}
        return lance_namespace.connect(
            "rest", {"uri": CATALOG, "headers.Authorization": f"Bearer {self.bearer}", "headers.Connection": CLOSE_EACH_REQUEST, **headers}
        )


def ok(answer: requests.Response) -> dict[str, Any]:
    assert answer.status_code == 200, f"{answer.request.method} {answer.request.url} -> {answer.status_code}: {answer.text[:500]}"
    return answer.json()


def rows_of(ids: range) -> pa.Table:
    return pa.table({"id": pa.array(list(ids), pa.int64()), "payload": pa.array([f"row-{i}" for i in ids])})


def _due_record(identity: Identity, table_uuid: str) -> dict[str, Any] | None:
    """What the catalog's list of due maintenance holds for a table, or `None`."""
    token: str | None = None
    while True:
        answered = ok(identity.http.get(f"{CATALOG}/management/v1/maintenance/due", params={"page_token": token} if token else {}, timeout=60))
        if (found := next((due for due in answered["tables"] if due["uuid"] == table_uuid), None)) is not None:
            return found
        if not (token := answered.get("page_token")):
            return None


def due_record_at(identity: Identity, table_uuid: str, *, version: int) -> dict[str, Any] | None:
    """The table's due record once a pass has read it at `version` or later, or as it stands after `COMMIT_PASS_SECONDS`."""
    deadline = time.monotonic() + COMMIT_PASS_SECONDS
    record = _due_record(identity, table_uuid)
    while (record is None or record["version"] < version) and time.monotonic() < deadline:
        time.sleep(5)
        record = _due_record(identity, table_uuid)
    return record


def due_record_once_cleared(identity: Identity, table_uuid: str) -> dict[str, Any] | None:
    """`None` once a pass has taken the table off the due list, or the record that still stands after `COMMIT_PASS_SECONDS`."""
    deadline = time.monotonic() + COMMIT_PASS_SECONDS
    while (record := _due_record(identity, table_uuid)) is not None and time.monotonic() < deadline:
        time.sleep(5)
    return record


def end_tenant(name: str, *, kind: tenants.Kind = "project") -> list[str]:
    """End the tenant or warehouse `name` as the estate admin, signed in again for it; what failed."""
    try:
        bearer = id_token(ADMIN_USER)
    except requests.RequestException as exc:
        return [f"{name}: the estate admin could not sign in to end it ({type(exc).__name__})"]
    return tenants.end(doors(bearer), CATALOG, name, kind=kind)


class Tenant:
    """A scratch project with a warehouse of the same id, a raw and a cleaned namespace, and the three people who use them.

    The pipeline may write both namespaces and the consumer may read cleaned.
    """

    def __init__(self, project: str | None = None, *, intent: str = "byo") -> None:
        """Name a new tenant for `intent`, or take up `project`, which an earlier session made. Neither creates it."""
        self.admin = Identity.person(ADMIN_USER)
        self.pipeline = Identity.person(PIPELINE_USER)
        self.consumer = Identity.person(CONSUMER_USER)
        self.project = project or tenants.stamped(intent)
        self.raw = f"{self.project}$raw"
        self.cleaned = f"{self.project}$cleaned"
        #: Every table the session made in the tenant.
        self.tables: list[str] = []
        #: Set by `create` just before its first call. Every event about the tenant is on the bus after this.
        self.created_at = datetime.now(UTC)
        #: Whether the session leaves the tenant standing for the soak.
        self.kept = False

    @property
    def people(self) -> dict[str, Identity]:
        """The three people, by the part each plays."""
        return {"admin": self.admin, "pipeline": self.pipeline, "consumer": self.consumer}

    def create(self) -> None:
        admin = self.admin
        self.created_at = datetime.now(UTC)
        tenants.record(self.project)
        ok(admin.http.post(f"{CATALOG}/management/v1/projects", json={"id": self.project}))
        ok(admin.http.post(f"{CATALOG}/management/v1/warehouses", json={"id": self.project, "project": self.project}))
        # Every write to cleaned must name its run.
        for namespace, properties in ((self.raw, {}), (self.cleaned, {"rask.requires_run": "true"})):
            ok(admin.http.post(f"{CATALOG}/v1/namespace/{namespace}/create", json={"properties": properties}))
            ok(admin.http.post(f"{CATALOG}/management/v1/namespace/{namespace}/access/grant", json={"user": self.pipeline.principal, "relation": "writer"}))
        ok(admin.http.post(f"{CATALOG}/management/v1/namespace/{self.cleaned}/access/grant", json={"user": self.consumer.principal, "relation": "reader"}))

    def tear_down(self) -> list[str]:
        """End the tenant with its bucket and every table in it; what failed."""
        return end_tenant(self.project)


def vended_store(identity: Identity, table_id: list[str]) -> tuple[Any, str, str]:
    """An S3 client on the credential that describing the table vends `identity`, with the table's bucket and prefix."""
    described = identity.namespace().describe_table(lance_namespace.DescribeTableRequest(id=table_id))
    vended = described.storage_options or {}
    bucket, _, prefix = str(described.location).removeprefix("s3://").partition("/")
    store = boto3.client(
        "s3",
        endpoint_url=vended[ENDPOINT],
        aws_access_key_id=vended["aws_access_key_id"],
        aws_secret_access_key=vended["aws_secret_access_key"],
        aws_session_token=vended["aws_session_token"],
        region_name=vended.get("region", "us-east-1"),
        config=Config(s3={"addressing_style": "path"}),
    )
    return store, bucket, prefix


def writes(rows: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """`(operation, version)` of each row that names a committed version, in feed order."""
    return [(str(lance_facet(row).get("operation")), int(lance_facet(row)["version"])) for row in rows if "version" in lance_facet(row)]


def tagged_rows(identity: Identity, table_id: list[str]) -> int:
    """How many rows a stock client reads at the version the pipeline's tag names."""
    return lance.dataset(namespace_client=identity.namespace(), table_id=table_id, version=READY_TAG).count_rows()


class NamedRun(BaseModel):
    """The run a write names: its id (a UUID), its job, and each input as a table id and the version read."""

    run_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    job_namespace: str = "byo-pipeline"
    job: str
    inputs: list[dict[str, Any]] = Field(default_factory=list)

    def context(self) -> dict[str, str]:
        """The headers that name this run on a request to the catalog."""
        named = {"x-rask-run-id": self.run_id, "x-rask-job-namespace": self.job_namespace, "x-rask-job": self.job}
        return named | {"x-rask-inputs": json.dumps(self.inputs)}

    def transaction_properties(self, *, author: str) -> dict[str, str]:
        """The transaction properties by which a stock client names this run on a commit it makes as `author`."""
        stamped = {"rask.run_id": self.run_id, "rask.job_namespace": self.job_namespace, "rask.job": self.job, "rask.author": author}
        return stamped | ({"rask.inputs": json.dumps(self.inputs)} if self.inputs else {})


class Commit(BaseModel):
    """One commit the pipeline made, at the version its write answered, with the run it named."""

    table: str
    #: `None` is main.
    branch: str | None = None
    version: int
    run: NamedRun
    #: The `rask.operation` that the catalog door stamps on a commit it makes. `None` for a commit a stock client made,
    #: which carries only what the client put on it.
    operation: str | None = None


class ScenarioRun(BaseModel):
    """What one drive did, and what the pipeline saw while it ran."""

    #: The commit feed's cursor before the pipeline's first write.
    start: int | None
    raw_table: str
    cleaned_table: str
    #: Every commit the pipeline made, in order.
    commits: list[Commit]
    #: Rows read with a second batch on main: at the tag while it still named the first version, on main, and at the tag
    #: once it was moved.
    tagged_rows_before_the_move: int
    main_rows_before_the_move: int
    tagged_rows_after_the_move: int
    #: Cleaned's feed rows through its second commit, the cursor after them, and a poll from that cursor.
    cleaned_rows: list[dict[str, Any]]
    cursor: int | None
    caught_up: dict[str, Any]


def drive(tenant: Tenant) -> ScenarioRun:
    """Run the pipeline once on `tenant` and record what it did and saw."""
    pipeline, consumer = tenant.pipeline, tenant.consumer
    raw_id, cleaned_id = [*tenant.raw.split("$"), "orders"], [*tenant.cleaned.split("$"), "orders"]
    raw_table, cleaned_table = "$".join(raw_id), "$".join(cleaned_id)
    start = head(pipeline)

    # Seed raw with stock pylance: a first load, then an increment.
    stock = pipeline.namespace()
    seed_run = NamedRun(job="byo-raw")
    seeded = lance.write_dataset(
        rows_of(range(4)),
        namespace_client=stock,
        table_id=raw_id,
        mode="create",
        data_storage_version="2.2",
        enable_stable_row_ids=True,
        transaction_properties=seed_run.transaction_properties(author=pipeline.principal),
    )
    tenant.tables.append(raw_table)
    increment_run = seed_run.model_copy(update={"run_id": str(uuid.uuid4())})
    increment = lance.write_dataset(
        rows_of(range(4, 8)),
        namespace_client=stock,
        table_id=raw_id,
        mode="append",
        transaction_properties=increment_run.transaction_properties(author=pipeline.principal),
    )
    commits = [Commit(table=raw_table, version=seeded.version, run=seed_run), Commit(table=raw_table, version=increment.version, run=increment_run)]

    # The feed says which version of raw to derive cleaned from.
    raw_rows, _ = follow(pipeline, since=start, table=raw_table, until=lambda rows: ("insert", 2) in writes(rows))
    raw_version = max(version for operation, version in writes(raw_rows) if operation == "insert")

    # Derive cleaned through the catalog's own write doors, naming the run and its input in headers.
    first_run = NamedRun(job="byo-cleaned", inputs=[{"table": raw_id, "version": raw_version}])
    cleaned_start = head(pipeline)
    created = pipeline.namespace(**first_run.context()).create_table(
        lance_namespace.CreateTableRequest(id=cleaned_id, mode="create"), encode_arrow_stream(rows_of(range(8)))
    )
    tenant.tables.append(cleaned_table)
    assert created.version is not None, f"cleaned's create answered version {created.version}"

    # Tag the vetted version. A reader of the tag keeps it while the next batch lands on main, until the tag is moved.
    stock.create_table_tag(lance_namespace.CreateTableTagRequest(id=cleaned_id, tag=READY_TAG, version=created.version))
    second_run = first_run.model_copy(update={"run_id": str(uuid.uuid4())})
    inserted = pipeline.namespace(**second_run.context()).insert_into_table(
        lance_namespace.InsertIntoTableRequest(id=cleaned_id, mode="append"), encode_arrow_stream(rows_of(range(8, 24)))
    )
    assert inserted.version is not None, f"cleaned's insert answered version {inserted.version}"
    commits += [
        Commit(table=cleaned_table, version=created.version, run=first_run, operation="create_table"),
        Commit(table=cleaned_table, version=inserted.version, run=second_run, operation="insert"),
    ]
    tagged_before = tagged_rows(consumer, cleaned_id)
    main_before = lance.dataset(namespace_client=stock, table_id=cleaned_id).count_rows()
    stock.update_table_tag(lance_namespace.UpdateTableTagRequest(id=cleaned_id, tag=READY_TAG, version=inserted.version))
    tagged_after = tagged_rows(consumer, cleaned_id)

    cleaned_rows, cursor = follow(pipeline, since=cleaned_start, table=cleaned_table, until=lambda rows: ("insert", 2) in writes(rows))
    caught_up = page(pipeline, since=cursor, table=cleaned_table).model_dump()

    # Cut a branch from cleaned and append to it with stock pylance.
    pipeline.namespace().create_table_branch(lance_namespace.CreateTableBranchRequest(id=cleaned_id, name=STAGING))
    branch_run = first_run.model_copy(update={"run_id": str(uuid.uuid4())})
    on_branch = lance.write_dataset(
        rows_of(range(24, 28)),
        lance.dataset(namespace_client=stock, table_id=cleaned_id).checkout_version((STAGING, None)),
        mode="append",
        transaction_properties=branch_run.transaction_properties(author=pipeline.principal),
    )
    commits.append(Commit(table=cleaned_table, branch=STAGING, version=on_branch.version, run=branch_run))
    # A commit is announced after it has landed, so the drive waits for its last one to be on the feed.
    follow(pipeline, since=cursor, table=cleaned_table, until=lambda rows: ("insert", on_branch.version) in writes(rows))

    return ScenarioRun(
        start=start,
        raw_table=raw_table,
        cleaned_table=cleaned_table,
        commits=commits,
        tagged_rows_before_the_move=tagged_before,
        main_rows_before_the_move=main_before,
        tagged_rows_after_the_move=tagged_after,
        cleaned_rows=cleaned_rows,
        cursor=cursor,
        caught_up=caught_up,
    )
