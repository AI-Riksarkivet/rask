"""Every Lance Namespace operation and rask's own admin operations, called on the deployed catalog by six kinds of user.

Each call must do what it asked, be declined with the spec's code 0, or be refused without changing or revealing
anything. The access each operation needs is written here by hand and never read from `model.fga`, so that a rule loosened
there turns a case red.
"""

import contextlib
import os
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any, Final, NoReturn

import byo_scenario as scenario
import correctness
import lance
import lance.namespace
import lance_namespace as ln
import lance_namespace_urllib3_client.models as wire
import pyarrow as pa
import pytest
import requests
import tenants
import yaml
from byo_scenario import CATALOG, Identity, Tenant
from credentials import Credential, credential
from lance_namespace_urllib3_client import ApiClient, Configuration
from lance_namespace_urllib3_client.api import TableApi
from lance_namespace_urllib3_client.exceptions import ApiException
from pydantic import BaseModel, ConfigDict, Field
from refusals import body_of, names_in, problem_code

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.options import ENDPOINT


#: The spec that lists the operations the catalog must serve.
SPEC = Path(__file__).resolve().parents[2] / "lance_docs" / "ns_catalog" / "spec.yaml"
WRITER_USER = os.environ.get("LANCE_E2E_WRITER_USER", "carol@example.com")
READER_USER = os.environ.get("LANCE_E2E_READER_USER", "dave@example.com")
OUTSIDER_USER = os.environ.get("LANCE_E2E_OUTSIDER_USER", "erin@example.com")
#: This must be somebody with no access at all in the shared tenant. The catalog answers 404 in place of 403 to a caller who
#: can read another namespace of the same warehouse.
TENANT_B_ADMIN_USER = os.environ.get("LANCE_E2E_TENANT_B_ADMIN_USER", "bob@example.com")
#: The token of a service account that has been granted nothing.
SERVICE_TOKEN = credential(Credential.SERVICE_TOKEN)
#: Error codes from the spec's `ErrorResponse.code`.
UNSUPPORTED, NAMESPACE_NOT_FOUND, NAMESPACE_NOT_EMPTY, TABLE_TAG_NOT_FOUND, INVALID_INPUT, PERMISSION_DENIED, INVALID_TABLE_STATE = 0, 1, 3, 8, 13, 15, 19

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.phase1,
    pytest.mark.skipif(
        not (scenario.LIVE and SERVICE_TOKEN), reason=f"{scenario.REQUIRES}, and the run's service-token credential (a service account's token)"
    ),
]


class Rung(IntEnum):
    """The levels of access to the test namespace, lowest first. Each level includes the ones below it.

    `ABOVE` is access that no user here has, such as the ownership of the warehouse or the project.
    """

    NONE = 0
    READER = 1
    WRITER = 2
    MODIFIER = 3
    OWNER = 4
    ABOVE = 5


class Role(StrEnum):
    """The users who call each operation."""

    OWNER = "owner"
    WRITER = "writer"
    READER = "reader"
    OUTSIDER = "outsider"
    TENANT_B_ADMIN = "tenant-b-admin"
    SERVICE = "service"


#: The access that `Scene.build` gives each user, on the test namespace and on the test label. The owner is also a
#: registrar of the warehouse, which a register asks.
HOLDS: Final[frozendict[Role, Rung]] = frozendict(
    {
        Role.OWNER: Rung.OWNER,
        Role.WRITER: Rung.WRITER,
        Role.READER: Rung.READER,
        Role.OUTSIDER: Rung.NONE,
        Role.TENANT_B_ADMIN: Rung.NONE,
        Role.SERVICE: Rung.NONE,
    }
)


class Target(BaseModel):
    """What one call acts on. Only the fields that the operation needs are set."""

    model_config = ConfigDict(frozen=True)

    table: list[str] = Field(default_factory=list)
    namespace: list[str] = Field(default_factory=list)
    name: str = ""
    location: str = ""
    row: int = 0
    staged: dict[str, Any] = Field(default_factory=dict)


class Answer(BaseModel):
    """What a call returned, or its error. `status` stays empty for pylance's client, whose errors carry none."""

    value: Any = None
    status: int | None = None
    code: int | None = None
    text: str = ""


def attempt(call: Callable[[], Any]) -> Answer:
    """Make a call and return its result or its error, whichever of the three clients made it."""
    try:
        value = call()
    except ln.LanceNamespaceError as error:
        return Answer(code=error.code, text=str(error))
    except ApiException as error:
        body = str(error.body or "")
        return Answer(status=error.status, code=problem_code(body), text=body)
    if not isinstance(value, requests.Response):
        return Answer(value=value)
    if value.ok:
        return Answer(value=value.json() if value.content else None, status=value.status_code)
    body = body_of(value)
    return Answer(status=value.status_code, code=problem_code(body), text=body)


def eventually(holds: Callable[[], bool], failure: str) -> None:
    """Wait until `holds` is true, and fail with `failure` when it takes too long."""
    deadline = time.monotonic() + scenario.SETTLE_SECONDS
    while not holds():
        assert time.monotonic() < deadline, f"{failure} within {scenario.SETTLE_SECONDS:.0f} s"
        time.sleep(1)


class Stager(lance.namespace.RestNamespace):
    """The normal client, but it keeps the request that would commit a write, so that a test can send it later."""

    staged: list[dict[str, Any]]

    def create_table_version(self, request: ln.CreateTableVersionRequest | Mapping[str, Any]) -> NoReturn:
        self.staged.append(dict(request))
        raise ln.UnsupportedOperationError("kept, not sent")


class Scene:
    """A namespace and a label with something for every operation to act on, and a client for each user.

    The namespace is separate from those of the shared scenario, whose tables and events other modules count. An object
    named `keep` or `keep-...` is what refused calls aim at, so no allowed call may use it up.
    """

    def __init__(self, tenant: Tenant, callers: dict[Role, Identity], tenant_b: str) -> None:
        self.tenant = tenant
        self.callers = callers
        self.tenant_b = tenant_b
        self.clients = {role: caller.namespace() for role, caller in callers.items()}
        self.owner = self.clients[Role.OWNER]
        self.suffix = uuid.uuid4().hex[:8]
        #: The test namespace, as a list of names and as the id used in a URL.
        self.path = [tenant.project, f"c2-{self.suffix}"]
        self.namespace = "$".join(self.path)
        self.table = [*self.path, "t"]
        self.schema = [*self.path, "schema"]
        self.keep = [*self.path, "keep"]
        self.txn = [*self.path, "txn"]
        #: A child namespace that holds a table, and one that holds nothing.
        self.full = [*self.path, "full"]
        self.empty = [*self.path, "empty"]
        #: Somebody who is none of the callers, for the owner to grant access to.
        self.grantee = f"{callers[Role.OUTSIDER].principal.split('~', 1)[0]}~c2-grantee-{uuid.uuid4().hex[:8]}"
        self.label = f"c2-label-{self.suffix}"
        self.location = ""
        self.namespace_uuid = ""
        #: The location of a dataset that was written straight to the store and that no table is registered at.
        self.loose = ""
        #: The location of such a dataset that a table is registered at.
        self.held = ""
        #: A commit to `table` that was prepared and never sent.
        self.staged: dict[str, Any] = {}
        #: The id of a finished transaction on `txn`.
        self.transaction = ""

    def build(self) -> None:
        """Create the namespace, give each user their access, and create the objects."""
        admin = self.tenant.admin
        created = scenario.ok(admin.http.post(f"{CATALOG}/v1/namespace/{self.namespace}/create", json={}, timeout=60))
        self.namespace_uuid = str(created["properties"][UUID_PROPERTY])
        for role, relation in ((Role.OWNER, "owner"), (Role.WRITER, "writer"), (Role.READER, "reader")):
            grant = {"user": self.callers[role].principal, "relation": relation}
            scenario.ok(admin.http.post(f"{CATALOG}/management/v1/namespace/{self.namespace}/access/grant", json=grant, timeout=60))
            eventually(lambda role=role: self.sees_namespace(role), f"the {role}'s grant was not seen")
        # A register asks a right on the warehouse beside the one on the namespace.
        registrar = {"user": self.callers[Role.OWNER].principal, "relation": "registrar"}
        scenario.ok(admin.http.post(f"{CATALOG}/management/v1/warehouse/{self.tenant.project}/access/grant", json=registrar, timeout=60))
        self.make_table("t", range(8))
        self.append(self.table, range(8, 10))
        self.owner.create_table_tag(ln.CreateTableTagRequest(id=self.table, tag="keep", version=1))
        self.owner.create_table_branch(ln.CreateTableBranchRequest(id=self.table, name="keep"))
        self.dataset(self.table).create_scalar_index("id", "BTREE")
        self.location = str(self.owner.describe_table(ln.DescribeTableRequest(id=self.table)).location)
        self.staged = self.stage(self.table)
        self.make_table("schema", range(4))
        self.add_column(self.schema, "keep_alter")
        self.add_column(self.schema, "keep_drop")
        self.make_namespace("keep")
        self.grant(self.keep, "reader")
        self.make_namespace("full")
        self.owner.create_table(ln.CreateTableRequest(id=[*self.full, "t"]), encode_arrow_stream(scenario.rows_of(range(3))))
        self.make_namespace("empty")
        for name in ("keep-drop", "keep-deregister", "keep-rename"):
            self.make_table(name)
        self.append(self.make_table("keep-restore"), range(3, 5))
        versions = self.make_table("keep-versions")
        self.append(versions, range(3, 5))
        self.append(versions, range(5, 7))
        self.loose = self.written_outside("loose")
        self.held = self.written_outside("held")
        self.owner.register_table(ln.RegisterTableRequest(id=[*self.path, "held"], location=self.held))
        self.append(self.make_table("txn"), range(3, 5))
        self.transaction = str(self.owner.restore_table(ln.RestoreTableRequest(id=self.txn, version=1)).transaction_id)
        self.make_label()

    def make_label(self) -> None:
        """Make the owner the label's curator, let the writer grant it to others, and grant it to the reader and the grantee.

        Only the estate admin can name a curator, by writing the OpenFGA tuple.
        """
        curator = {"user": self.callers[Role.OWNER].principal, "relation": "curator", "object": f"classification:{self.label}"}
        scenario.ok(self.tenant.admin.http.post(f"{CATALOG}/management/v1/access/tuples", json=curator, timeout=60))
        eventually(lambda: self.label_permission(Role.OWNER, "can_grant_pass_grants"), "the owner's curator was not seen")
        for relation in ("apply", "pass_grants"):
            self.label_grant(Role.OWNER, self.callers[Role.WRITER].principal, relation)
        eventually(lambda: self.label_permission(Role.WRITER, "can_grant_apply"), "the writer's delegation was not seen")
        for grantee in (self.callers[Role.READER].principal, self.grantee):
            self.label_grant(Role.WRITER, grantee, "apply")

    def remove_label(self) -> list[str]:
        """Delete every grant on the label, since deleting the tenant leaves them. Returns those that are still there."""
        for held in self.label_tuples():
            self.tenant.admin.http.delete(f"{CATALOG}/management/v1/access/tuples", json=held, timeout=60)
        return [f"{held['user']} {held['relation']}" for held in self.label_tuples()]

    def properties(self, role: Role) -> dict[str, str]:
        """The connection settings of a normal client acting as `role`."""
        return {"uri": CATALOG, "headers.Authorization": f"Bearer {self.callers[role].bearer}", "headers.Connection": scenario.CLOSE_EACH_REQUEST}

    def generated(self, role: Role) -> TableApi:
        """The client generated from the spec, for the three operations that pylance 15.0.0's client lacks."""
        return TableApi(ApiClient(Configuration(host=CATALOG), header_name="Authorization", header_value=f"Bearer {self.callers[role].bearer}"))

    def sees_namespace(self, role: Role) -> bool:
        """Whether `role` can read the namespace yet. A new grant takes a moment to apply everywhere."""
        return attempt(lambda: self.clients[role].describe_namespace(ln.DescribeNamespaceRequest(id=self.path))).code is None

    def http(self, role: Role) -> requests.Session:
        return self.callers[role].http

    def foreign(self, role: Role, *, names_tenant: bool) -> set[str]:
        """The names that a refusal of `role` must not reveal. The project is one unless `names_tenant` says the URL has it."""
        tenant = set() if names_tenant else {self.tenant.project}
        return {self.location, self.tenant_b, *tenant, *(caller.principal for other, caller in self.callers.items() if other is not role)}

    def dataset(self, table: list[str]) -> lance.LanceDataset:
        return lance.dataset(namespace_client=self.owner, table_id=table)

    def versions(self, table: list[str]) -> list[int]:
        found: list[int] = []
        token: str | None = None
        while True:
            page = self.owner.list_table_versions(ln.ListTableVersionsRequest(id=table, page_token=token))
            found += [int(version.version) for version in page.versions]
            token = page.page_token
            if not token:
                return sorted(found)

    def latest(self, table: list[str]) -> int:
        return self.versions(table)[-1]

    def manifest(self, table: list[str], version: int) -> str:
        """The manifest path of `version`, as the version listing gives it."""
        listed = self.owner.list_table_versions(ln.ListTableVersionsRequest(id=table))
        return next(str(entry.manifest_path) for entry in listed.versions if entry.version == version)

    def rows(self, table: list[str]) -> int:
        return self.dataset(table).count_rows()

    def ids(self, table: list[str]) -> list[int]:
        return sorted(self.dataset(table).to_table(columns=["id"]).column("id").to_pylist())

    def exists(self, table: list[str]) -> bool:
        return attempt(lambda: self.owner.table_exists(ln.TableExistsRequest(id=table))).code is None

    def tags(self, table: list[str]) -> dict[str, int]:
        return {name: int(tag["version"]) for name, tag in self.dataset(table).tags.list().items()}

    def branches(self, table: list[str]) -> list[str]:
        return sorted(self.dataset(table).branches.list())

    def indices(self, table: list[str]) -> list[str]:
        return sorted(index.name for index in self.dataset(table).describe_indices())

    def columns(self, table: list[str]) -> list[str]:
        return list(self.dataset(table).schema.names)

    def field_metadata(self, table: list[str], field: str) -> dict[str, str]:
        metadata = self.dataset(table).schema.field(field).metadata or {}
        return {key.decode(): value.decode() for key, value in metadata.items()}

    def children(self) -> list[str]:
        return sorted(self.owner.list_namespaces(ln.ListNamespacesRequest(id=self.path)).namespaces)

    def tables(self, *, declared: bool = False) -> list[str]:
        return sorted(self.owner.list_tables(ln.ListTablesRequest(id=self.path, include_declared=declared)).tables)

    def access(self, namespace: list[str]) -> dict[str, list[str]]:
        """The users that hold each permission on `namespace`."""
        body = scenario.ok(self.http(Role.OWNER).post(f"{CATALOG}/management/v1/namespace/{'$'.join(namespace)}/access/list", json={}, timeout=60))
        return {grant["relation"]: sorted(grant["users"]) for grant in body["grants"]}

    def granted(self, namespace: list[str], relation: str) -> bool:
        """Whether the grantee can do on `namespace` what `relation` allows."""
        door = "can_create_table" if relation == "writer" else "can_get_metadata"
        return any(self.grantee in user for user in self.access(namespace).get(door, []))

    def label_permission(self, role: Role, permission: str) -> bool:
        """Whether `role` holds `permission` on the label yet. A 403 means that the grant does not apply yet."""
        answer = self.http(role).post(f"{CATALOG}/management/v1/classification/{self.label}/access/my-permissions", timeout=60)
        if answer.status_code == 403:
            return False
        return bool(scenario.ok(answer)["permissions"].get(permission))

    def label_tuples(self) -> list[dict[str, Any]]:
        """Every grant on the label."""
        found: list[dict[str, Any]] = []
        params = {"object": f"classification:{self.label}"}
        while True:
            page = scenario.ok(self.tenant.admin.http.get(f"{CATALOG}/management/v1/access/tuples", params=params, timeout=60))
            found += page["tuples"]
            if not page.get("continuation"):
                return found
            params["continuation"] = page["continuation"]

    def label_holders(self, relation: str) -> list[str]:
        """The users that hold `relation` on the label."""
        return sorted(held["user"] for held in self.label_tuples() if held["relation"] == relation)

    def as_admin(self, path: str) -> requests.Response:
        return self.tenant.admin.http.get(f"{CATALOG}{path}", timeout=60)

    def warehouses_of(self, project: str) -> list[str]:
        """The ids of `project`'s warehouses."""
        ids: list[str] = []
        token: str | None = None
        while True:
            params = {"page_token": token} if token else None
            page = scenario.ok(self.tenant.admin.http.get(f"{CATALOG}/management/v1/warehouses", params=params, timeout=60))
            ids.extend(str(record["id"]) for record in page["warehouses"] if record["project"] == project)
            token = page.get("page_token")
            if not token:
                return sorted(ids)

    def make_table(self, name: str, ids: range = range(3)) -> list[str]:
        table = [*self.path, name]
        self.owner.create_table(ln.CreateTableRequest(id=table), encode_arrow_stream(scenario.rows_of(ids)))
        return table

    def append(self, table: list[str], ids: range) -> None:
        self.owner.insert_into_table(ln.InsertIntoTableRequest(id=table), encode_arrow_stream(scenario.rows_of(ids)))

    def add_column(self, table: list[str], name: str) -> None:
        self.owner.alter_table_add_columns(ln.AlterTableAddColumnsRequest(id=table, new_columns=[wire.AddColumnsEntry(name=name, expression="id")]))

    def make_namespace(self, name: str) -> list[str]:
        namespace = [*self.path, name]
        self.owner.create_namespace(ln.CreateNamespaceRequest(id=namespace))
        return namespace

    def grant(self, namespace: list[str], relation: str) -> None:
        body = {"user": self.grantee, "relation": relation}
        scenario.ok(self.http(Role.OWNER).post(f"{CATALOG}/management/v1/namespace/{'$'.join(namespace)}/access/grant", json=body, timeout=60))

    def label_grant(self, role: Role, grantee: str, relation: str) -> None:
        """As `role`, grant `grantee` the `relation` on the label."""
        body = {"user": grantee, "relation": relation}
        scenario.ok(self.http(role).post(f"{CATALOG}/management/v1/classification/{self.label}/access/grant", json=body, timeout=60))

    def written_outside(self, name: str) -> str:
        """Write a dataset straight to the bucket, for a call to register as a table. Returns its location.

        A table that the catalog created cannot be used, since the catalog refuses to register its own directories.
        """
        bucket = self.location.removeprefix("s3://").split("/", 1)[0]
        relative = f"{self.path[-1]}-outside/{name}"
        rows = scenario.rows_of(range(3))
        lance.write_dataset(
            rows, f"s3://{bucket}/{relative}", storage_options=correctness.store_options().in_clear(), data_storage_version="2.2", enable_stable_row_ids=True
        )
        return relative

    def stage(self, table: list[str]) -> dict[str, Any]:
        """Prepare an append of two rows without sending it. Returns the request that would commit it."""
        stager = Stager(**self.properties(Role.OWNER))
        stager.staged = []
        # pylance turns the error that `Stager` raises into an `OSError`.
        with contextlib.suppress(OSError):
            lance.write_dataset(scenario.rows_of(range(4000, 4002)), namespace_client=stager, table_id=table, mode="append")
        assert len(stager.staged) == 1, f"pylance staged {len(stager.staged)} commits for one append"
        return stager.staged[0]

    def query(self) -> ln.QueryTableRequest:
        """A query for the ids 0, 1 and 2. The empty vector makes it a plain scan."""
        return ln.QueryTableRequest(
            id=self.table,
            k=10,
            vector=wire.QueryTableRequestVector(single_vector=[]),
            filter="id < 3",
            columns=wire.QueryTableRequestColumns(column_names=["id"]),
        )


def _slug(role: Role) -> str:
    """`role` in a form that a column name allows."""
    return str(role).replace("-", "_")


def _queried_ids(data: bytes) -> list[int]:
    """The ids in a query's Arrow answer."""
    return sorted(pa.ipc.open_file(pa.BufferReader(data)).read_all().column("id").to_pylist())


def _all_tables(client: ln.LanceNamespace) -> list[str]:
    """Every table that `ListAllTables` shows the caller."""
    found: list[str] = []
    token: str | None = None
    while True:
        page = client.list_all_tables(ln.ListTablesRequest(page_token=token))
        found += list(page.tables)
        token = page.page_token
        if not token:
            return found


def _tag_code(scene: Scene, tag: str) -> int | None:
    """The error code of reading `tag`, or `None` when it exists."""
    return attempt(lambda: scene.owner.get_table_tag_version(ln.GetTableTagVersionRequest(id=scene.table, tag=tag))).code


def _nothing(scene: Scene, target: Target) -> None:
    """Used for a read, which has no change to look for."""


def _unshown(scene: Scene, role: Role, target: Target, value: object, before: object) -> tuple[object, object]:
    raise AssertionError("this door holds no answered call to what it asked for")


def _at_table(scene: Scene, role: Role, allowed: bool) -> Target:
    return Target(table=scene.table)


def _at_schema(scene: Scene, role: Role, allowed: bool) -> Target:
    return Target(table=scene.schema)


def _at_namespace(scene: Scene, role: Role, allowed: bool) -> Target:
    return Target(namespace=scene.path)


def _version_and_rows(scene: Scene, target: Target) -> tuple[int, int]:
    return scene.latest(target.table), scene.rows(target.table)


class Door(BaseModel):
    """One operation, the access it needs, and how to call and check it.

    Attributes:
        rung: The lowest access that allows the call.
        declined: Whether the catalog answers an allowed caller with the spec's code 0.
        refused: The HTTP status and the spec code that a refused caller gets.
        names_tenant: Whether the URL contains the project's name, which a refusal may then repeat.
        aim: Picks what to act on. An allowed call that uses up its object gets one of its own.
        send: Makes the call as a user.
        watch: Reads what the call could change.
        shows: Returns what an allowed call did and what it should have done, given its result and what `watch` read before.
    """

    model_config = ConfigDict(frozen=True)

    operation: str
    rung: Rung
    declined: bool = False
    refused: tuple[int | None, int] = (None, PERMISSION_DENIED)
    names_tenant: bool = True
    aim: Callable[[Scene, Role, bool], Target] = _at_table
    send: Callable[[Scene, Role, Target], Any]
    watch: Callable[[Scene, Target], object] = _nothing
    shows: Callable[[Scene, Role, Target, Any, Any], tuple[object, object]] = _unshown


def _fresh_table(prefix: str, standing: str) -> Callable[[Scene, Role, bool], Target]:
    """A new table for an allowed call, and `standing` for a refused one."""

    def aim(scene: Scene, role: Role, allowed: bool) -> Target:
        return Target(table=scene.make_table(f"{prefix}-{role}") if allowed else [*scene.path, standing], name=f"{prefix}-{role}-renamed")

    return aim


def _fresh_child(prefix: str, *, granted: str = "") -> Callable[[Scene, Role, bool], Target]:
    """A new child namespace for an allowed call, and `keep` for a refused one.

    `prefix` must differ from every table's name here, since a namespace and a table cannot share one.
    """

    def aim(scene: Scene, role: Role, allowed: bool) -> Target:
        if not allowed:
            return Target(namespace=scene.keep)
        child = scene.make_namespace(f"{prefix}-{role}")
        if granted:
            scene.grant(child, granted)
        return Target(namespace=child)

    return aim


def _fresh_column(prefix: str) -> Callable[[Scene, Role, bool], Target]:
    """A new column for an allowed call, and `keep_<prefix>` for a refused one."""

    def aim(scene: Scene, role: Role, allowed: bool) -> Target:
        if not allowed:
            return Target(table=scene.schema, name=f"keep_{prefix}")
        name = f"{prefix}_{_slug(role)}"
        scene.add_column(scene.schema, name)
        return Target(table=scene.schema, name=name)

    return aim


def _fresh_tag(prefix: str) -> Callable[[Scene, Role, bool], Target]:
    """A new tag at version 1 for an allowed call, and `keep` for a refused one."""

    def aim(scene: Scene, role: Role, allowed: bool) -> Target:
        if not allowed:
            return Target(table=scene.table, name="keep")
        scene.owner.create_table_tag(ln.CreateTableTagRequest(id=scene.table, tag=f"{prefix}-{role}", version=1))
        return Target(table=scene.table, name=f"{prefix}-{role}")

    return aim


def _fresh_branch(scene: Scene, role: Role, allowed: bool) -> Target:
    """A new branch for an allowed delete, and `keep` for a refused one."""
    if not allowed:
        return Target(table=scene.table, name="keep")
    scene.owner.create_table_branch(ln.CreateTableBranchRequest(id=scene.table, name=f"gone-{role}"))
    return Target(table=scene.table, name=f"gone-{role}")


def _fresh_registration(scene: Scene, role: Role, allowed: bool) -> Target:
    """A new unregistered dataset for an allowed call, and the shared one for a refused one."""
    if not allowed:
        return Target(table=[*scene.path, "registered-refused"], location=scene.loose)
    return Target(table=[*scene.path, f"registered-{role}"], location=scene.written_outside(f"loose-{role}"))


def _fresh_versions(scene: Scene, role: Role, allowed: bool) -> Target:
    """A new table with three versions for an allowed delete, and `keep-versions` for a refused one."""
    if not allowed:
        return Target(table=[*scene.path, "keep-versions"])
    table = scene.make_table(f"versions-{role}")
    scene.append(table, range(3, 5))
    scene.append(table, range(5, 7))
    return Target(table=table)


def _fresh_index(scene: Scene, role: Role, allowed: bool) -> Target:
    """A new table with an index for an allowed drop, and the shared table for a refused one."""
    if not allowed:
        return Target(table=scene.table)
    table = scene.make_table(f"index-{role}")
    scene.dataset(table).create_scalar_index("id", "BTREE")
    return Target(table=table)


def _fresh_row(scene: Scene, role: Role, allowed: bool) -> Target:
    """A new row for an allowed delete, and a row that must stay for a refused one."""
    if not allowed:
        return Target(table=scene.table, row=7)
    row = 3000 + list(Role).index(role)
    scene.append(scene.table, range(row, row + 1))
    return Target(table=scene.table, row=row)


def _fresh_stage(scene: Scene, role: Role, allowed: bool) -> Target:
    """A newly prepared commit for an allowed call, and the shared one for a refused one."""
    return Target(table=scene.table, staged=scene.stage(scene.table) if allowed else scene.staged)


def _vend(tier: str) -> Callable[[Scene, Role, Target], requests.Response]:
    def send(scene: Scene, role: Role, target: Target) -> requests.Response:
        path = f"{CATALOG}/management/v1/table/{'%24'.join(target.table)}/credentials"
        return scene.http(role).post(path, params={"tier": tier}, json={"id": target.table}, timeout=60)

    return send


def _vended(scene: Scene, role: Role, target: Target, value: Any, before: Any) -> tuple[object, object]:
    options = (value.get("credentials") or value).get("storage_options") or {}
    return {"aws_access_key_id", "aws_secret_access_key", "aws_session_token", ENDPOINT} <= set(options), True


def _access_door(verb: str, relation: str) -> Callable[[Scene, Role, Target], requests.Response]:
    def send(scene: Scene, role: Role, target: Target) -> requests.Response:
        body = {"user": scene.grantee, "relation": relation}
        return scene.http(role).post(f"{CATALOG}/management/v1/namespace/{'$'.join(target.namespace)}/access/{verb}", json=body, timeout=60)

    return send


def _fresh_label_holder(scene: Scene, role: Role, allowed: bool) -> Target:
    """Somebody newly granted the label for an allowed revoke, and the shared grantee for a refused one.

    The writer makes the grant, though a writer may not take one back.
    """
    if not allowed:
        return Target(name=scene.grantee)
    holder = f"{scene.grantee.split('~', 1)[0]}~c2-apply-{uuid.uuid4().hex[:8]}"
    scene.label_grant(Role.WRITER, holder, "apply")
    return Target(name=holder)


def _revoke_label_apply(scene: Scene, role: Role, target: Target) -> requests.Response:
    body = {"user": target.name, "relation": "apply"}
    return scene.http(role).post(f"{CATALOG}/management/v1/classification/{scene.label}/access/revoke", json=body, timeout=60)


def _project_warehouses(scene: Scene, target: Target) -> list[str]:
    return scene.warehouses_of(scene.tenant.project)


def _project_members(scene: Scene, target: Target) -> object:
    return scenario.ok(scene.as_admin(f"/management/v1/projects/{scene.tenant.project}/members"))


SPEC_DOORS: tuple[Door, ...] = (
    Door(
        operation="CreateNamespace",
        rung=Rung.WRITER,
        aim=lambda s, role, allowed: Target(namespace=[*s.path, f"ns-made-{role}"]),
        send=lambda s, role, t: s.clients[role].create_namespace(ln.CreateNamespaceRequest(id=t.namespace)),
        watch=lambda s, t: s.children(),
        shows=lambda s, role, t, value, before: (s.children(), sorted([*before, t.namespace[-1]])),
    ),
    Door(
        operation="ListNamespaces",
        rung=Rung.READER,
        aim=_at_namespace,
        send=lambda s, role, t: s.clients[role].list_namespaces(ln.ListNamespacesRequest(id=t.namespace)),
        shows=lambda s, role, t, value, before: (sorted(value.namespaces), s.children()),
    ),
    Door(
        operation="DescribeNamespace",
        rung=Rung.READER,
        aim=_at_namespace,
        send=lambda s, role, t: s.clients[role].describe_namespace(ln.DescribeNamespaceRequest(id=t.namespace)),
        shows=lambda s, role, t, value, before: (value.properties, {UUID_PROPERTY: s.namespace_uuid}),
    ),
    Door(
        operation="DropNamespace",
        rung=Rung.OWNER,
        aim=_fresh_child("ns-dropped"),
        send=lambda s, role, t: s.clients[role].drop_namespace(ln.DropNamespaceRequest(id=t.namespace)),
        watch=lambda s, t: s.children(),
        shows=lambda s, role, t, value, before: (s.children(), [child for child in before if child != t.namespace[-1]]),
    ),
    Door(
        operation="NamespaceExists",
        rung=Rung.READER,
        aim=_at_namespace,
        send=lambda s, role, t: s.clients[role].namespace_exists(ln.NamespaceExistsRequest(id=t.namespace)),
        shows=lambda s, role, t, value, before: (value, ln.NamespaceExistsResponse()),
    ),
    Door(
        operation="ListTables",
        rung=Rung.READER,
        aim=_at_namespace,
        send=lambda s, role, t: s.clients[role].list_tables(ln.ListTablesRequest(id=t.namespace)),
        # The spec's default includes tables that are declared and hold no data yet.
        shows=lambda s, role, t, value, before: (sorted(value.tables), s.tables(declared=True)),
    ),
    # Everybody who is signed in may call this, and gets only the tables they may read.
    Door(
        operation="ListAllTables",
        rung=Rung.NONE,
        send=lambda s, role, t: _all_tables(s.clients[role]),
        shows=lambda s, role, t, value, before: ("$".join(t.table) in value, HOLDS[role] >= Rung.READER),
    ),
    # Registering needs more access than creating, since it gives a name to data that the caller may have no right to.
    Door(
        operation="RegisterTable",
        rung=Rung.MODIFIER,
        aim=_fresh_registration,
        send=lambda s, role, t: s.clients[role].register_table(ln.RegisterTableRequest(id=t.table, location=t.location)),
        watch=lambda s, t: s.exists(t.table),
        shows=lambda s, role, t, value, before: (s.ids(t.table), [0, 1, 2]),
    ),
    Door(
        operation="DescribeTable",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].describe_table(ln.DescribeTableRequest(id=t.table)),
        shows=lambda s, role, t, value, before: ((value.table, value.location), ("t", s.location)),
    ),
    Door(
        operation="TableExists",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].table_exists(ln.TableExistsRequest(id=t.table)),
        shows=lambda s, role, t, value, before: (value, ln.TableExistsResponse()),
    ),
    Door(
        operation="DropTable",
        rung=Rung.OWNER,
        aim=_fresh_table("dropped", "keep-drop"),
        send=lambda s, role, t: s.clients[role].drop_table(ln.DropTableRequest(id=t.table)),
        watch=lambda s, t: s.exists(t.table),
        shows=lambda s, role, t, value, before: (s.exists(t.table), False),
    ),
    Door(
        operation="DeregisterTable",
        rung=Rung.OWNER,
        aim=_fresh_table("deregistered", "keep-deregister"),
        send=lambda s, role, t: s.clients[role].deregister_table(ln.DeregisterTableRequest(id=t.table)),
        watch=lambda s, t: s.exists(t.table),
        shows=lambda s, role, t, value, before: (s.exists(t.table), False),
    ),
    # A restore only adds a version, so allowed calls can use the shared table too.
    Door(
        operation="RestoreTable",
        rung=Rung.OWNER,
        aim=lambda s, role, allowed: Target(table=[*s.path, "keep-restore"]),
        send=lambda s, role, t: s.clients[role].restore_table(ln.RestoreTableRequest(id=t.table, version=1)),
        watch=lambda s, t: s.latest(t.table),
        shows=lambda s, role, t, value, before: ((s.latest(t.table), s.ids(t.table)), (before + 1, [0, 1, 2])),
    ),
    Door(
        operation="RenameTable",
        rung=Rung.OWNER,
        aim=_fresh_table("renamed", "keep-rename"),
        send=lambda s, role, t: s.clients[role].rename_table(ln.RenameTableRequest(id=t.table, new_table_name=t.name)),
        watch=lambda s, t: (s.exists(t.table), s.exists([*s.path, t.name])),
        shows=lambda s, role, t, value, before: ((s.exists(t.table), s.exists([*s.path, t.name])), (False, True)),
    ),
    Door(
        operation="UpdateTableSchemaMetadata",
        rung=Rung.WRITER,
        send=lambda s, role, t: s.clients[role].update_table_schema_metadata(
            ln.UpdateTableSchemaMetadataRequest(id=t.table, metadata={f"by-{role}": str(role)})
        ),
        watch=lambda s, t: s.latest(t.table),
        shows=lambda s, role, t, value, before: ((value.metadata or {}).get(f"by-{role}"), str(role)),
    ),
    Door(
        operation="ListTableVersions",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].list_table_versions(ln.ListTableVersionsRequest(id=t.table)),
        shows=lambda s, role, t, value, before: (sorted(int(version.version) for version in value.versions), s.versions(t.table)),
    ),
    Door(
        operation="CreateTableVersion",
        rung=Rung.WRITER,
        aim=_fresh_stage,
        send=lambda s, role, t: s.clients[role].create_table_version(dict(t.staged)),
        watch=lambda s, t: s.latest(t.table),
        shows=lambda s, role, t, value, before: (s.latest(t.table), t.staged["version"]),
    ),
    Door(
        operation="DescribeTableVersion",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].describe_table_version(ln.DescribeTableVersionRequest(id=t.table, version=1)),
        shows=lambda s, role, t, value, before: (
            (value.version.version, value.version.manifest_path),
            (1, s.manifest(t.table, 1)),
        ),
    ),
    Door(
        operation="BatchDeleteTableVersions",
        rung=Rung.OWNER,
        aim=_fresh_versions,
        send=lambda s, role, t: s.clients[role].batch_delete_table_versions(
            ln.BatchDeleteTableVersionsRequest(id=t.table, ranges=[wire.VersionRange(start_version=2, end_version=3)]).to_dict()
        ),
        watch=lambda s, t: s.versions(t.table),
        shows=lambda s, role, t, value, before: (s.versions(t.table), [1, 3]),
    ),
    # The catalog checks one table's commit at a time, so it declines both batch operations. The caller still needs the
    # access that each named table's own operation needs.
    Door(
        operation="BatchCreateTableVersions",
        rung=Rung.WRITER,
        declined=True,
        refused=(403, PERMISSION_DENIED),
        send=lambda s, role, t: s.generated(role).batch_create_table_versions(
            ln.BatchCreateTableVersionsRequest(
                entries=[ln.CreateTableVersionEntry(id=t.table, version=s.staged["version"], manifest_path=s.staged["manifest_path"])]
            )
        ),
        watch=lambda s, t: s.latest(t.table),
    ),
    Door(
        operation="BatchCommitTables",
        rung=Rung.OWNER,
        declined=True,
        refused=(403, PERMISSION_DENIED),
        send=lambda s, role, t: s.generated(role).batch_commit_tables(
            ln.BatchCommitTablesRequest(operations=[ln.CommitTableOperation(deregister_table=ln.DeregisterTableRequest(id=t.table))])
        ),
        watch=lambda s, t: s.exists(t.table),
    ),
    Door(
        operation="AlterTableAlterColumns",
        rung=Rung.WRITER,
        aim=_fresh_column("alter"),
        send=lambda s, role, t: s.clients[role].alter_table_alter_columns(
            ln.AlterTableAlterColumnsRequest(id=t.table, alterations=[wire.AlterColumnsEntry(path=t.name, rename=f"{t.name}_renamed")])
        ),
        watch=lambda s, t: s.columns(t.table),
        shows=lambda s, role, t, value, before: (
            (t.name in s.columns(t.table), f"{t.name}_renamed" in s.columns(t.table)),
            (False, True),
        ),
    ),
    Door(
        operation="UpdateFieldMetadata",
        rung=Rung.WRITER,
        refused=(403, PERMISSION_DENIED),
        aim=_at_schema,
        send=lambda s, role, t: s.generated(role).update_field_metadata(
            "$".join(t.table), ln.UpdateFieldMetadataRequest(updates=[wire.UpdateFieldMetadataEntry(path="id", metadata={f"by-{role}": str(role)})])
        ),
        watch=lambda s, t: s.latest(t.table),
        shows=lambda s, role, t, value, before: (s.field_metadata(t.table, "id").get(f"by-{role}"), str(role)),
    ),
    Door(
        operation="AlterTableDropColumns",
        rung=Rung.WRITER,
        aim=_fresh_column("drop"),
        send=lambda s, role, t: s.clients[role].alter_table_drop_columns(ln.AlterTableDropColumnsRequest(id=t.table, columns=[t.name])),
        watch=lambda s, t: s.columns(t.table),
        shows=lambda s, role, t, value, before: (t.name in s.columns(t.table), False),
    ),
    Door(
        operation="GetTableStats",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].get_table_stats(ln.GetTableStatsRequest(id=t.table)),
        shows=lambda s, role, t, value, before: (value.num_rows, s.rows(t.table)),
    ),
    Door(
        operation="InsertIntoTable",
        rung=Rung.WRITER,
        send=lambda s, role, t: s.clients[role].insert_into_table(
            ln.InsertIntoTableRequest(id=t.table),
            encode_arrow_stream(scenario.rows_of(range(1000 + 10 * list(Role).index(role), 1002 + 10 * list(Role).index(role)))),
        ),
        watch=_version_and_rows,
        shows=lambda s, role, t, value, before: ((value.num_inserted_rows, s.rows(t.table)), (2, before[1] + 2)),
    ),
    Door(
        operation="MergeInsertIntoTable",
        rung=Rung.WRITER,
        send=lambda s, role, t: s.clients[role].merge_insert_into_table(
            ln.MergeInsertIntoTableRequest(id=t.table, on=["id"], when_matched_update_all=True, when_not_matched_insert_all=True),
            encode_arrow_stream(pa.table({"id": pa.array([0, 2000 + list(Role).index(role)], pa.int64()), "payload": pa.array([f"merged by {role}"] * 2)})),
        ),
        watch=_version_and_rows,
        shows=lambda s, role, t, value, before: ((value.num_updated_rows, value.num_inserted_rows), (1, 1)),
    ),
    Door(
        operation="UpdateTable",
        rung=Rung.WRITER,
        send=lambda s, role, t: s.clients[role].update_table(
            ln.UpdateTableRequest(id=t.table, updates=[["payload", f"'updated by {role}'"]], predicate="id = 1")
        ),
        watch=_version_and_rows,
        shows=lambda s, role, t, value, before: (value.updated_rows, 1),
    ),
    Door(
        operation="DeleteFromTable",
        rung=Rung.WRITER,
        aim=_fresh_row,
        send=lambda s, role, t: s.clients[role].delete_from_table(ln.DeleteFromTableRequest(id=t.table, predicate=f"id = {t.row}")),
        watch=_version_and_rows,
        shows=lambda s, role, t, value, before: (t.row in s.ids(t.table), False),
    ),
    Door(
        operation="QueryTable",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].query_table(s.query()),
        shows=lambda s, role, t, value, before: (_queried_ids(value.data), [0, 1, 2]),
    ),
    Door(
        operation="CountTableRows",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].count_table_rows(ln.CountTableRowsRequest(id=t.table)),
        shows=lambda s, role, t, value, before: (value.count, s.rows(t.table)),
    ),
    Door(
        operation="CreateTable",
        rung=Rung.WRITER,
        aim=lambda s, role, allowed: Target(table=[*s.path, f"made-{role}"]),
        send=lambda s, role, t: s.clients[role].create_table(ln.CreateTableRequest(id=t.table), encode_arrow_stream(scenario.rows_of(range(3)))),
        watch=lambda s, t: s.exists(t.table),
        shows=lambda s, role, t, value, before: (s.ids(t.table), [0, 1, 2]),
    ),
    Door(
        operation="ExplainTableQueryPlan",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].explain_table_query_plan(ln.ExplainTableQueryPlanRequest(id=t.table, query=s.query())),
        shows=lambda s, role, t, value, before: (("LanceRead" in value, "projection=[id]" in value), (True, True)),
    ),
    Door(
        operation="AnalyzeTableQueryPlan",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].analyze_table_query_plan(
            ln.AnalyzeTableQueryPlanRequest(id=t.table, k=10, vector=wire.QueryTableRequestVector(single_vector=[]), filter="id < 3")
        ),
        shows=lambda s, role, t, value, before: (("AnalyzeExec" in value, "output_rows=3" in value), (True, True)),
    ),
    Door(
        operation="AlterTableAddColumns",
        rung=Rung.WRITER,
        aim=_at_schema,
        send=lambda s, role, t: s.clients[role].alter_table_add_columns(
            ln.AlterTableAddColumnsRequest(id=t.table, new_columns=[wire.AddColumnsEntry(name=f"added_{_slug(role)}", expression="id * 2")])
        ),
        watch=lambda s, t: s.columns(t.table),
        shows=lambda s, role, t, value, before: (f"added_{_slug(role)}" in s.columns(t.table), True),
    ),
    Door(
        operation="AlterTableBackfillColumns",
        rung=Rung.WRITER,
        declined=True,
        aim=_at_schema,
        send=lambda s, role, t: s.clients[role].alter_table_backfill_columns(ln.AlterTableBackfillColumnsRequest(id=t.table, column="payload")),
        watch=lambda s, t: s.latest(t.table),
    ),
    # No view can exist, since creating one is declined, so nobody holds a relation on one.
    Door(
        operation="RefreshMaterializedView",
        rung=Rung.ABOVE,
        aim=lambda s, role, allowed: Target(table=[*s.path, "view"]),
        send=lambda s, role, t: s.clients[role].refresh_materialized_view(ln.RefreshMaterializedViewRequest(id=t.table)),
        watch=lambda s, t: s.tables(),
    ),
    Door(
        operation="CreateMaterializedView",
        rung=Rung.WRITER,
        declined=True,
        aim=lambda s, role, allowed: Target(table=[*s.path, f"view-{role}"]),
        send=lambda s, role, t: s.clients[role].create_materialized_view(
            ln.CreateMaterializedViewRequest(id=t.table, kind="query", source_query="SELECT id FROM t", output_schema="{}")
        ),
        watch=lambda s, t: s.tables(),
    ),
    # The lakehouse builds no index. Users build one on their own compute and commit it.
    Door(
        operation="CreateTableIndex",
        rung=Rung.WRITER,
        declined=True,
        send=lambda s, role, t: s.clients[role].create_table_index(ln.CreateTableIndexRequest(id=t.table, column="id", index_type="BTREE")),
        watch=lambda s, t: (s.latest(t.table), s.indices(t.table)),
    ),
    Door(
        operation="CreateTableScalarIndex",
        rung=Rung.WRITER,
        declined=True,
        send=lambda s, role, t: s.clients[role].create_table_scalar_index(ln.CreateTableIndexRequest(id=t.table, column="id", index_type="BTREE")),
        watch=lambda s, t: (s.latest(t.table), s.indices(t.table)),
    ),
    Door(
        operation="ListTableIndices",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].list_table_indices(ln.ListTableIndicesRequest(id=t.table)),
        shows=lambda s, role, t, value, before: (sorted(index.index_name for index in value.indexes), s.indices(t.table)),
    ),
    Door(
        operation="DescribeTableIndexStats",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].describe_table_index_stats(ln.DescribeTableIndexStatsRequest(id=t.table, index_name="id_idx")),
        shows=lambda s, role, t, value, before: ((value.index_type, value.num_indices), ("BTree", 1)),
    ),
    Door(
        operation="DropTableIndex",
        rung=Rung.WRITER,
        aim=_fresh_index,
        send=lambda s, role, t: s.clients[role].drop_table_index(ln.DropTableIndexRequest(id=t.table, index_name="id_idx")),
        watch=lambda s, t: s.indices(t.table),
        shows=lambda s, role, t, value, before: ("id_idx" in s.indices(t.table), False),
    ),
    Door(
        operation="ListTableTags",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].list_table_tags(ln.ListTableTagsRequest(id=t.table)),
        shows=lambda s, role, t, value, before: (sorted(value.tags), sorted(s.tags(t.table))),
    ),
    Door(
        operation="GetTableTagVersion",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].get_table_tag_version(ln.GetTableTagVersionRequest(id=t.table, tag="keep")),
        shows=lambda s, role, t, value, before: (value.version, 1),
    ),
    Door(
        operation="DeclareTable",
        rung=Rung.WRITER,
        aim=lambda s, role, allowed: Target(table=[*s.path, f"declared-{role}"]),
        send=lambda s, role, t: s.clients[role].declare_table(ln.DeclareTableRequest(id=t.table)),
        watch=lambda s, t: s.tables(declared=True),
        shows=lambda s, role, t, value, before: (
            (t.table[-1] in s.tables(declared=True), {"aws_access_key_id", "aws_secret_access_key", "aws_session_token"} <= set(value.storage_options or {})),
            (True, True),
        ),
    ),
    Door(
        operation="CreateTableTag",
        rung=Rung.OWNER,
        aim=lambda s, role, allowed: Target(table=s.table, name=f"made-{role}"),
        send=lambda s, role, t: s.clients[role].create_table_tag(ln.CreateTableTagRequest(id=t.table, tag=t.name, version=1)),
        watch=lambda s, t: s.tags(t.table),
        shows=lambda s, role, t, value, before: (s.tags(t.table).get(t.name), 1),
    ),
    Door(
        operation="DeleteTableTag",
        rung=Rung.OWNER,
        aim=_fresh_tag("gone"),
        send=lambda s, role, t: s.clients[role].delete_table_tag(ln.DeleteTableTagRequest(id=t.table, tag=t.name)),
        watch=lambda s, t: s.tags(t.table),
        shows=lambda s, role, t, value, before: ((t.name in s.tags(t.table), _tag_code(s, t.name)), (False, TABLE_TAG_NOT_FOUND)),
    ),
    Door(
        operation="UpdateTableTag",
        rung=Rung.OWNER,
        aim=_fresh_tag("moved"),
        send=lambda s, role, t: s.clients[role].update_table_tag(ln.UpdateTableTagRequest(id=t.table, tag=t.name, version=2)),
        watch=lambda s, t: s.tags(t.table),
        shows=lambda s, role, t, value, before: (s.tags(t.table).get(t.name), 2),
    ),
    Door(
        operation="ListTableBranches",
        rung=Rung.READER,
        send=lambda s, role, t: s.clients[role].list_table_branches(ln.ListTableBranchesRequest(id=t.table)),
        shows=lambda s, role, t, value, before: (sorted(value.branches), s.branches(t.table)),
    ),
    Door(
        operation="CreateTableBranch",
        rung=Rung.OWNER,
        aim=lambda s, role, allowed: Target(table=s.table, name=f"made-{role}"),
        send=lambda s, role, t: s.clients[role].create_table_branch(ln.CreateTableBranchRequest(id=t.table, name=t.name)),
        watch=lambda s, t: s.branches(t.table),
        shows=lambda s, role, t, value, before: (t.name in s.branches(t.table), True),
    ),
    Door(
        operation="DeleteTableBranch",
        rung=Rung.OWNER,
        aim=_fresh_branch,
        send=lambda s, role, t: s.clients[role].delete_table_branch(ln.DeleteTableBranchRequest(id=t.table, name=t.name)),
        watch=lambda s, t: s.branches(t.table),
        shows=lambda s, role, t, value, before: (t.name in s.branches(t.table), False),
    ),
    # A transaction's id is its table's id followed by its own. The spec's transaction status ignores case.
    Door(
        operation="DescribeTransaction",
        rung=Rung.READER,
        aim=lambda s, role, allowed: Target(table=s.txn),
        send=lambda s, role, t: s.clients[role].describe_transaction(ln.DescribeTransactionRequest(id=[*t.table, s.transaction])),
        shows=lambda s, role, t, value, before: (str(value.status).lower(), "succeeded"),
    ),
    Door(
        operation="AlterTransaction",
        rung=Rung.WRITER,
        declined=True,
        aim=lambda s, role, allowed: Target(table=s.txn),
        send=lambda s, role, t: s.clients[role].alter_transaction(
            ln.AlterTransactionRequest(
                id=[*t.table, s.transaction],
                actions=[wire.AlterTransactionAction(set_status_action=wire.AlterTransactionSetStatus(status="Canceled"))],
            )
        ),
        watch=lambda s, t: s.latest(t.table),
    ),
)

#: rask's own operations beside the spec's. A refused delete of a warehouse or project answers 404, so that it does not tell
#: whether the thing exists. Those deletes do not ask for a cascade, so one that is wrongly allowed fails on what is inside.
MANAGEMENT_DOORS: tuple[Door, ...] = (
    Door(
        operation="VendReadCredentials",
        rung=Rung.READER,
        refused=(403, PERMISSION_DENIED),
        send=_vend("read"),
        shows=_vended,
    ),
    Door(
        operation="VendWriteCredentials",
        rung=Rung.WRITER,
        refused=(403, PERMISSION_DENIED),
        send=_vend("write"),
        shows=_vended,
    ),
    Door(
        operation="GrantNamespaceRung",
        rung=Rung.OWNER,
        refused=(403, PERMISSION_DENIED),
        aim=_fresh_child("ns-granted"),
        send=_access_door("grant", "writer"),
        watch=lambda s, t: s.access(t.namespace),
        shows=lambda s, role, t, value, before: (s.granted(t.namespace, "writer"), True),
    ),
    Door(
        operation="RevokeNamespaceRung",
        rung=Rung.OWNER,
        refused=(403, PERMISSION_DENIED),
        aim=_fresh_child("ns-revoked", granted="reader"),
        send=_access_door("revoke", "reader"),
        watch=lambda s, t: s.access(t.namespace),
        shows=lambda s, role, t, value, before: (s.granted(t.namespace, "reader"), False),
    ),
    Door(
        operation="RevokeClassificationApply",
        rung=Rung.OWNER,
        refused=(403, PERMISSION_DENIED),
        names_tenant=False,
        aim=_fresh_label_holder,
        send=_revoke_label_apply,
        watch=lambda s, t: s.label_holders("apply"),
        shows=lambda s, role, t, value, before: (any(t.name in user for user in s.label_holders("apply")), False),
    ),
    Door(
        operation="DeleteWarehouse",
        rung=Rung.ABOVE,
        refused=(404, NAMESPACE_NOT_FOUND),
        send=lambda s, role, t: s.http(role).delete(f"{CATALOG}/management/v1/warehouses/{s.tenant.project}", timeout=60),
        watch=lambda s, t: s.as_admin(f"/management/v1/warehouses/{s.tenant.project}").status_code,
    ),
    Door(
        operation="CreateProjectWarehouse",
        rung=Rung.ABOVE,
        refused=(403, PERMISSION_DENIED),
        send=lambda s, role, t: s.http(role).post(
            f"{CATALOG}/management/v1/warehouses", json={"id": f"c2w-{role}-{s.suffix}", "project": s.tenant.project}, timeout=120
        ),
        watch=_project_warehouses,
    ),
    Door(
        operation="GrantProjectRole",
        rung=Rung.ABOVE,
        refused=(403, PERMISSION_DENIED),
        send=lambda s, role, t: s.http(role).put(
            f"{CATALOG}/management/v1/projects/{s.tenant.project}/members", json={"user": s.grantee, "relation": "member"}, timeout=60
        ),
        watch=_project_members,
    ),
    Door(
        operation="DeleteProject",
        rung=Rung.ABOVE,
        refused=(404, NAMESPACE_NOT_FOUND),
        send=lambda s, role, t: s.http(role).delete(f"{CATALOG}/management/v1/projects/{s.tenant.project}", timeout=60),
        watch=lambda s, t: s.as_admin(f"/management/v1/projects/{s.tenant.project}").status_code,
    ),
)

DOORS: Final[frozendict[str, Door]] = frozendict({door.operation: door for door in (*SPEC_DOORS, *MANAGEMENT_DOORS)})

#: Every operation in the spec. One that is missing from `DOORS` fails its cases.
OPERATIONS: list[str] = [
    operation["operationId"]
    for path in yaml.safe_load(SPEC.read_text(encoding="utf-8"))["paths"].values()
    for operation in path.values()
    if "operationId" in operation
]

CELLS = [
    pytest.param(operation, role, id=f"{operation}-{role}") for operation in (*OPERATIONS, *(door.operation for door in MANAGEMENT_DOORS)) for role in Role
]


@pytest.fixture(scope="module")
def tenant_b_admin() -> Identity:
    return Identity.person(TENANT_B_ADMIN_USER)


@pytest.fixture(scope="module")
def tenant_b(byo_tenant: Tenant, tenant_b_admin: Identity) -> Iterator[str]:
    """A second tenant with an admin of its own, who creates its warehouse. It is removed afterwards.

    That shows the admin has real rights in another tenant, which must not help them in the shared one.
    """
    admin, bob = byo_tenant.admin, tenant_b_admin
    project = tenants.stamped("c2b")
    tenants.record(project)
    try:
        scenario.ok(admin.http.post(f"{CATALOG}/management/v1/projects", json={"id": project}, timeout=60))
        scenario.ok(admin.http.put(f"{CATALOG}/management/v1/projects/{project}/members", json={"user": bob.principal, "relation": "admin"}, timeout=60))
        made = {"id": project, "project": project}
        eventually(
            lambda: bob.http.post(f"{CATALOG}/management/v1/warehouses", json=made, timeout=120).status_code == 200,
            f"bob, made admin of {project}, did not make its warehouse",
        )
        yield project
    finally:
        left = scenario.end_tenant(project)
        assert not left, f"tenant B {project} was not fully removed: {left}"


@pytest.fixture(scope="module")
def scene(byo_tenant: Tenant, tenant_b: str, tenant_b_admin: Identity) -> Iterator[Scene]:
    """The scene in the shared tenant. Deleting the tenant removes the scene's namespace, but not its label."""
    service = Identity(SERVICE_TOKEN)
    assert service.principal.startswith("kubernetes~system:serviceaccount:"), f"the service token proves {service.principal}, which is no service account"
    callers = {
        Role.OWNER: byo_tenant.pipeline,
        Role.WRITER: Identity.person(WRITER_USER),
        Role.READER: Identity.person(READER_USER),
        Role.OUTSIDER: Identity.person(OUTSIDER_USER),
        Role.TENANT_B_ADMIN: tenant_b_admin,
        Role.SERVICE: service,
    }
    made = Scene(byo_tenant, callers, tenant_b)
    try:
        made.build()
        yield made
    finally:
        left = made.remove_label()
        assert not left, f"the matrix label {made.label} still holds {left}"


@pytest.mark.parametrize(("operation", "role"), CELLS)
def test_each_door_answers_each_principal_what_its_rung_owes(scene: Scene, operation: str, role: Role) -> None:
    """A user with enough access gets what they asked for, or the spec's code 0 where the catalog declines the operation.

    Anybody else is refused. The refusal changes nothing and names nothing that the caller did not send.
    """
    door = DOORS[operation]
    allowed = HOLDS[role] >= door.rung
    target = door.aim(scene, role, allowed)
    before = door.watch(scene, target)

    answer = attempt(lambda: door.send(scene, role, target))

    if not allowed:
        assert (answer.status, answer.code) == door.refused, answer.text
        assert door.watch(scene, target) == before, f"a refused {operation} changed what it acts on"
        assert not names_in(answer.text, scene.foreign(role, names_tenant=door.names_tenant)), answer.text
    elif door.declined:
        assert answer.code == UNSUPPORTED, answer.text
        assert door.watch(scene, target) == before, f"a declined {operation} changed what it acts on"
    else:
        assert answer.code is None, answer.text
        observed, expected = door.shows(scene, role, target, answer.value, before)
        assert observed == expected


def _unchanged(scene: Scene) -> None:
    """Used where the test checks the answer alone."""


class Rule(BaseModel):
    """A request by somebody with enough access, the error code it must get, and what must stay as it was.

    `code` is `None` where the request must succeed.
    """

    model_config = ConfigDict(frozen=True)

    send: Callable[[Scene], Any]
    code: int | None
    watch: Callable[[Scene], object] = _unchanged


def _unapproved_blob_base(scene: Scene) -> requests.Response:
    """Create a table whose blobs may live in a bucket that nobody approved.

    `external_blob_base` is rask's own parameter and not in the Lance client's request, so the call is plain HTTP.
    """
    rows = pa.table({"id": pa.array([0], pa.int64()), "image": lance.blob_array([b"bytes"])})
    return scene.http(Role.OWNER).post(
        f"{CATALOG}/v1/table/{scene.namespace}$blob-refused/create",
        params={"external_blob_base": "s3://c2-unapproved/blobs/"},
        data=encode_arrow_stream(rows),
        headers={"content-type": ARROW_STREAM_MEDIA_TYPE},
        timeout=120,
    )


#: Each request is sent by somebody whose access allows it, so that only the rule can refuse it.
RULES: dict[str, Rule] = {
    "hierarchy-a-table-directly-in-a-warehouse": Rule(
        send=lambda s: s.tenant.admin.namespace().create_table(
            ln.CreateTableRequest(id=[s.tenant.project, f"root-{s.suffix}"]), encode_arrow_stream(scenario.rows_of(range(1)))
        ),
        code=INVALID_INPUT,
    ),
    "hierarchy-a-warehouse-made-at-a-namespace-door": Rule(
        send=lambda s: s.tenant.admin.namespace().create_namespace(ln.CreateNamespaceRequest(id=[f"top-{s.suffix}"])),
        code=INVALID_INPUT,
    ),
    "hierarchy-populated-namespace-drop": Rule(
        send=lambda s: s.owner.drop_namespace(ln.DropNamespaceRequest(id=s.path)),
        code=NAMESPACE_NOT_EMPTY,
        watch=lambda s: s.tables(),
    ),
    # The spec lets `Overwrite` replace a namespace. rask allows that only for an empty one.
    "LH-037-overwrite-of-a-populated-namespace": Rule(
        send=lambda s: s.owner.create_namespace(ln.CreateNamespaceRequest(id=s.full, mode="Overwrite")),
        code=NAMESPACE_NOT_EMPTY,
        watch=lambda s: sorted(s.owner.list_tables(ln.ListTablesRequest(id=s.full)).tables),
    ),
    "LH-037-overwrite-of-an-empty-namespace": Rule(
        send=lambda s: s.owner.create_namespace(ln.CreateNamespaceRequest(id=s.empty, mode="Overwrite")),
        code=None,
        watch=lambda s: s.children(),
    ),
    "LH-203-a-branch-named-into-a-layout-directory": Rule(
        send=lambda s: s.owner.create_table_branch(ln.CreateTableBranchRequest(id=s.table, name="layout/_versions")),
        code=INVALID_INPUT,
        watch=lambda s: s.branches(s.table),
    ),
    "LH-203-a-branch-nested-in-another": Rule(
        send=lambda s: s.owner.create_table_branch(ln.CreateTableBranchRequest(id=s.table, name="keep/inner")),
        code=INVALID_TABLE_STATE,
        watch=lambda s: s.branches(s.table),
    ),
    "LH-204-a-register-at-a-held-location": Rule(
        send=lambda s: s.owner.register_table(ln.RegisterTableRequest(id=[*s.path, "alias"], location=s.held)),
        code=INVALID_INPUT,
        watch=lambda s: s.exists([*s.path, "alias"]),
    ),
    # The last part of a table's location is the directory that the catalog made for it.
    "LH-520-a-register-in-the-catalogs-layout": Rule(
        send=lambda s: s.owner.register_table(ln.RegisterTableRequest(id=[*s.path, "layout"], location=s.location.rstrip("/").rsplit("/", 1)[-1])),
        code=INVALID_INPUT,
        watch=lambda s: s.exists([*s.path, "layout"]),
    ),
    "LH-205-a-warehouse-in-another-store": Rule(
        send=lambda s: s.http(Role.TENANT_B_ADMIN).post(
            f"{CATALOG}/management/v1/warehouses",
            json={"id": f"c2x-{s.suffix}", "project": s.tenant_b, "endpoint": "http://foreign-store.invalid:9000"},
            timeout=120,
        ),
        code=INVALID_INPUT,
        watch=lambda s: s.warehouses_of(s.tenant_b),
    ),
    "LH-208-a-writer-setting-a-provenance-key": Rule(
        send=lambda s: s.clients[Role.WRITER].update_table_schema_metadata(ln.UpdateTableSchemaMetadataRequest(id=s.table, metadata={"rask.run_id": "forged"})),
        code=INVALID_INPUT,
        watch=lambda s: s.latest(s.table),
    ),
    "LH-209-an-unapproved-external-blob-base": Rule(
        send=_unapproved_blob_base,
        code=INVALID_INPUT,
        watch=lambda s: s.exists([*s.path, "blob-refused"]),
    ),
}


@pytest.mark.parametrize("case", list(RULES))
def test_a_governance_rule_answers_a_caller_who_clears_the_gate(scene: Scene, case: str) -> None:
    """Having enough access does not get a request past rask's own rules. A refusal carries the spec's code."""
    rule = RULES[case]
    before = rule.watch(scene)

    answer = attempt(lambda: rule.send(scene))

    assert (answer.code, rule.watch(scene)) == (rule.code, before), answer.text


def test_lancedb_opens_a_table_through_the_namespace_and_reads_its_rows(scene: Scene) -> None:
    """A reader who uses lancedb gets the table's location and a credential from the catalog, and every row."""
    import lancedb

    database = lancedb.namespace.connect_namespace("rest", scene.properties(Role.READER))

    read = database.open_table(scene.table[-1], namespace_path=scene.path).to_arrow()

    assert sorted(read.column("id").to_pylist()) == scene.ids(scene.table)
