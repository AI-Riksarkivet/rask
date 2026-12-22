"""Check that an upgrade from the previous release keeps what users made, also while both releases serve.

Each phase is a command, and one that finds differences fails and names them all. `seed` fills the previous release and
records what it reads there. `both` writes through a pod of each release and reads each write through the other. `verify`
reads everything back after the rollout. `audits` compares maintenance's audit logs from before, during and after.

The previous release must be able to answer every request here, so use only catalog endpoints it already has.
"""

import argparse
import ast
import sys
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import lance
import lance_namespace
import requests
from byo_scenario import CLOSE_EACH_REQUEST, NamedRun, rows_of
from credentials import Credential, credential
from principals import DEX_CLIENT, DEX_SCOPE
from pydantic import BaseModel, ConfigDict

from catalog.services.declaration import Declaration
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.governed import fga_model
from lakehouse.naming import CATALOG_DELIMITER, uuid_of


PROJECT: Final = "upgrade-lane"
RAW: Final = f"{PROJECT}$raw"
CURATED: Final = f"{PROJECT}$curated"
#: The table both pods insert into during the rollout.
EVENTS: Final = f"{RAW}$events"
#: Dropped by the seed and undropped after the upgrade.
SCRATCH: Final = f"{RAW}$scratch"
#: Dropped by the seed and undropped by the new pod during the rollout.
RESTORED: Final = f"{RAW}$restored"
#: Kept by the seed and dropped by the new pod during the rollout.
DOOMED: Final = f"{RAW}$doomed"
#: Derived from `EVENTS`: every commit to it names a run that read `EVENTS`.
DAILY: Final = f"{CURATED}$daily"
TABLES: Final = (EVENTS, DAILY)
NAMESPACES: Final = (RAW, CURATED)
TAG: Final = "first"
ROLE: Final = "analysts"
#: How long the warehouse keeps a dropped table: longer than any run of these phases.
GRACE_DAYS: Final = 7
#: The action every access question asks about.
READ: Final = "can_read_data"
#: The catalog's default names for the estate and the estate's own warehouse in the authorization store.
ESTATE_ROOT, ESTATE_WAREHOUSE = "estate:rask", "warehouse:lance_catalog"
#: The development Dex's user for each part. The analyst reads through a role and the reader through a direct grant, the
#: grantee is granted during the rollout, and the stranger never.
PEOPLE: Final = frozendict(
    admin="alice@example.com",
    pipeline="publisher@rask.internal",
    analyst="dave@example.com",
    reader="erin@example.com",
    grantee="carol@example.com",
    stranger="bob@example.com",
)
#: The questions "may this person read this table" put to every pod.
ASKED: Final = tuple((table, part) for table in TABLES for part in ("analyst", "reader", "stranger", "grantee"))
CONTRACT: Final = frozendict(
    apiVersion="v3.0.2",
    kind="DataContract",
    id="daily",
    version="1.0.0",
    status="active",
    schema=[{"name": "daily", "properties": [{"name": "id", "physicalType": "int64"}, {"name": "payload", "physicalType": "string"}]}],
)
#: How long the seed waits for the provenance of its commits.
SETTLE_SECONDS: Final = 120.0
#: How long one pod waits to read the provenance of the other pod's commit. The catalog later records any commit that is
#: missing its provenance, after `LANCE_COMMIT_RECONCILE_GRACE_SECONDS` (600 s by default). A wait that long would hide
#: that the committing pod did not record its own.
RUN_READ_SECONDS: Final = 20.0
#: The one action that a `reader` grant on a table gives on the namespace above it.
PARENT_ACTION: Final = "can_get_metadata"


class DoorError(RuntimeError):
    """An HTTP request was not answered with a 2xx status."""

    def __init__(self, method: str, url: str, answer: requests.Response) -> None:
        super().__init__(f"{method} {url} -> {answer.status_code}: {answer.content.decode('utf-8', errors='replace')[:500]}")


class DifferenceError(AssertionError):
    """What was read is not what was expected. The message holds one line per difference."""

    def __init__(self, differences: Sequence[str]) -> None:
        super().__init__("\n".join(differences))


def sign_in(dex: str, email: str) -> str:
    """A bearer token for `email`, from Dex's password grant."""
    answer = requests.post(
        f"{dex.rstrip('/')}/token",
        data={
            "grant_type": "password",
            "client_id": DEX_CLIENT,
            "client_secret": credential(Credential.DEX_SECRET),
            "username": email,
            "password": "password",
            "scope": DEX_SCOPE,
        },
        timeout=30,
    )
    if answer.status_code != 200:
        raise DoorError("POST", f"{dex}/token ({email})", answer)
    return str(answer.json()["id_token"])


def id_of(name: str) -> list[str]:
    """The segments of `name`, as Lance Namespace requests take an identifier."""
    return name.split(CATALOG_DELIMITER)


def path(name: str) -> str:
    """`name` as one URL path segment."""
    return quote(name, safe=CATALOG_DELIMITER)


class Caller:
    """One person at one catalog pod."""

    def __init__(self, catalog: str, bearer: str) -> None:
        self.catalog = catalog.rstrip("/")
        self.bearer = bearer
        self.http = requests.Session()
        self.http.headers["authorization"] = f"Bearer {bearer}"
        self.http.headers["connection"] = CLOSE_EACH_REQUEST

    def call(self, method: str, route: str, **sent: Any) -> Any:
        """The JSON body of a successful answer.

        Raises:
            DoorError: The status is not 2xx.
        """
        answer = self.http.request(method, f"{self.catalog}{route}", timeout=120, **sent)
        if not 200 <= answer.status_code < 300:
            raise DoorError(method, f"{self.catalog}{route}", answer)
        return answer.json()

    def namespace(self, **context: str) -> lance_namespace.LanceNamespace:
        """A stock namespace client for this pod, which sends `context` as headers on every call."""
        headers = {f"headers.{name}": value for name, value in context.items()}
        return lance_namespace.connect(
            "rest", {"uri": self.catalog, "headers.Authorization": f"Bearer {self.bearer}", "headers.Connection": CLOSE_EACH_REQUEST, **headers}
        )


class Pod:
    """One catalog pod, with a caller for each part in `PEOPLE`."""

    def __init__(self, catalog: str, bearers: dict[str, str]) -> None:
        self.catalog = catalog
        self.parts = {part: Caller(catalog, bearer) for part, bearer in bearers.items()}

    @property
    def admin(self) -> Caller:
        return self.parts["admin"]

    @property
    def pipeline(self) -> Caller:
        return self.parts["pipeline"]


def signed_in(dex: str) -> dict[str, str]:
    """A bearer token for each part in `PEOPLE`."""
    return {part: sign_in(dex, email) for part, email in PEOPLE.items()}


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True)


class TableState(_Record):
    """A table as a stock client reads it."""

    uuid: str
    version: int
    versions: list[int]
    tags: dict[str, int]
    ids: list[int]


class Asked(_Record):
    """One access question and its answer."""

    table: str
    part: str
    allowed: bool


class Estate(_Record):
    """What one pod answers about everything these phases made."""

    listed: dict[str, list[str]]
    tables: dict[str, TableState]
    asked: list[Asked]
    #: The users who may take each action the pod's release defines, by `<kind> <name> <action>`. Empty where nobody may.
    grants: dict[str, list[str]]
    assignees: list[str]
    labels: dict[str, Any]
    contract: dict[str, Any] | None
    #: The provenance of each version of `DAILY`.
    provenance: dict[int, dict[str, Any]]
    upstream: dict[str, Any]
    trash: list[dict[str, Any]]


class Seeded(_Record):
    """What the seed made, and what the previous release answers about it."""

    people: dict[str, str]
    role: str
    scratch_uuid: str
    scratch_ids: list[int]
    restored_uuid: str
    restored_ids: list[int]
    doomed_uuid: str
    estate: Estate


class PodWrite(_Record):
    """One pod's insert into `EVENTS` during the rollout, and the table on which it made the grantee a reader."""

    pod: str
    version: int
    ids: list[int]
    granted: str


class RunCommit(_Record):
    """One pod's commit to `DAILY` during the rollout, by a run that read `EVENTS` at `input_version`."""

    pod: str
    version: int
    ids: list[int]
    run_id: str
    input_version: int


class Written(_Record):
    """Both pods' writes, and what the new pod answers after them."""

    old: PodWrite
    new: PodWrite
    old_run: RunCommit
    new_run: RunCommit
    estate: Estate


def table_state(stock: lance_namespace.LanceNamespace, table: str) -> TableState:
    """`table` as the client `stock` reads it."""
    table_id = id_of(table)
    described = stock.describe_table(lance_namespace.DescribeTableRequest(id=table_id, load_detailed_metadata=True))
    dataset = lance.dataset(namespace_client=stock, table_id=table_id)
    return TableState(
        uuid=uuid_of(described.properties) or "",
        version=int(described.version or 0),
        versions=sorted(int(listed["version"]) for listed in dataset.versions()),
        tags={name: int(held["version"]) for name, held in dataset.tags.list().items()},
        ids=sorted(dataset.to_table(columns=["id"])["id"].to_pylist()),
    )


def grants_on(admin: Caller, kind: str, name: str) -> dict[str, list[str]]:
    """The users who may take each action on an object, by `<kind> <name> <action>`."""
    listed = admin.call("POST", f"/management/v1/{kind}/{path(name)}/access/list", json={})
    return {f"{kind} {name} {held['relation']}": sorted(held["users"]) for held in listed["grants"]}


def assignees_of(admin: Caller, role: str) -> list[str]:
    """Who is directly in a role, sorted. A release answers each as `{user, since}`, or as the bare user before it said since when."""
    assignees = admin.call("GET", f"/management/v1/projects/{PROJECT}/roles/{role}").get("assignees") or []
    return sorted(held if isinstance(held, str) else held["user"] for held in assignees)


def read_estate(pod: Pod, *, people: dict[str, str], role: str) -> Estate:
    """Everything these phases made, as `pod` answers it."""
    admin, stock = pod.admin, pod.pipeline.namespace()
    listed = {name: sorted(stock.list_tables(lance_namespace.ListTablesRequest(id=id_of(name))).tables) for name in NAMESPACES}
    asked = [
        Asked(
            table=table,
            part=part,
            allowed=bool(admin.call("POST", f"/management/v1/table/{path(table)}/access/check", json={"user": people[part], "relation": READ})["allowed"]),
        )
        for table, part in ASKED
    ]
    grants = {**grants_on(admin, kind, name) for kind, names in (("namespace", NAMESPACES), ("table", TABLES)) for name in names}
    tables = {table: table_state(stock, table) for table in TABLES}
    return Estate(
        listed=listed,
        tables=tables,
        asked=asked,
        grants=grants,
        assignees=assignees_of(admin, role),
        labels=admin.call("POST", f"/management/v1/table/{path(DAILY)}/labels/describe")["labels"],
        contract=admin.call("POST", f"/management/v1/table/{path(DAILY)}/contract/describe").get("contract"),
        provenance={
            version: admin.call("GET", f"/management/v1/table/{path(DAILY)}/provenance", params={"version": version}) for version in tables[DAILY].versions
        },
        upstream=admin.call("GET", f"/management/v1/table/{path(DAILY)}/upstream"),
        trash=sorted(admin.call("GET", f"/management/v1/warehouses/{PROJECT}/trash")["objects"], key=lambda entry: str(entry["uuid"])),
    )


def differences(expected: Estate, read: Estate, where: str) -> list[str]:
    """One line for each item of `read` that is not as `expected`, starting with `where`."""
    found: list[str] = []
    wanted, got = expected.model_dump(), read.model_dump()
    for field, value in wanted.items():
        if isinstance(value, dict):
            for key in sorted(set(value) | set(got[field]), key=str):
                if value.get(key) != got[field].get(key):
                    found.append(f"{where}: {field}[{key}]: expected {value.get(key)!r}, read {got[field].get(key)!r}")
        elif value != got[field]:
            found.append(f"{where}: {field}: expected {value!r}, read {got[field]!r}")
    return found


def shared_actions(estate: Estate, *, previous: Estate) -> Estate:
    """`estate` with the grants on only the actions both releases define, so that pods of both can be compared.

    `previous` is any reading by the previous release, which lists every action it defines. This tree's model says what the
    new release defines, so an action its pod leaves out of a listing still counts as a difference.
    """
    kept = {}
    for key, users in estate.grants.items():
        kind, _, action = key.split(" ")
        if key in previous.grants and fga_model.defines(kind, action):
            kept[key] = users
    return estate.model_copy(update={"grants": kept})


def unshared_actions(previous: Estate, new: Estate) -> list[str]:
    """`<action> on a <kind>` for each action that only one of the two releases lists."""
    return sorted({f"{action} on a {kind}" for kind, _, action in (key.split(" ") for key in previous.grants.keys() ^ new.grants.keys())})


def require(found: Sequence[str]) -> None:
    """Fail unless `found` is empty.

    Raises:
        DifferenceError: `found` holds a difference.
    """
    if found:
        raise DifferenceError(found)


def waited(read: Callable[[], Estate], complete: Callable[[Estate], bool]) -> Estate:
    """Call `read` until `complete` accepts its result or `SETTLE_SECONDS` have passed, and return the last result."""
    deadline = time.monotonic() + SETTLE_SECONDS
    estate = read()
    while not complete(estate) and time.monotonic() < deadline:
        time.sleep(3)
        estate = read()
    return estate


def provenance_recorded(estate: Estate) -> bool:
    """Whether the provenance of every version of `DAILY` names an input."""
    return all(answer.get("inputs") for answer in estate.provenance.values())


def seed(dex: str, catalog: str) -> Seeded:
    """Fill the previous release with one of each thing a user can make, and record what it answers about them."""
    pod = Pod(catalog, signed_in(dex))
    admin, pipeline = pod.admin, pod.pipeline
    people = {part: str(caller.call("GET", "/management/v1/me")["sub"]) for part, caller in pod.parts.items()}
    admin.call("POST", "/management/v1/projects", json={"id": PROJECT})
    admin.call("POST", "/management/v1/warehouses", json={"id": PROJECT, "project": PROJECT, "delete_profile": {"mode": "soft", "grace_days": GRACE_DAYS}})
    admin.call("POST", f"/v1/namespace/{path(RAW)}/create", json={"properties": {}})
    admin.call("POST", f"/v1/namespace/{path(CURATED)}/create", json={"properties": {"rask.requires_run": "true"}})
    for name in NAMESPACES:
        admin.call("POST", f"/management/v1/namespace/{path(name)}/access/grant", json={"user": people["pipeline"], "relation": "writer"})
    role = str(admin.call("POST", f"/management/v1/projects/{PROJECT}/roles", json={"name": ROLE})["id"])
    admin.call("PUT", f"/management/v1/projects/{PROJECT}/roles/{role}/assignees", json={"user": people["analyst"]})
    admin.call("POST", f"/management/v1/namespace/{path(CURATED)}/access/grant", json={"user": f"role:{role}#assignee", "relation": "reader"})

    stock = pipeline.namespace()
    events_id = id_of(EVENTS)
    lance.write_dataset(
        rows_of(range(4)),
        namespace_client=stock,
        table_id=events_id,
        mode="create",
        data_storage_version="2.2",
        enable_stable_row_ids=True,
        transaction_properties=NamedRun(job_namespace="upgrade-lane", job="events").transaction_properties(author=people["pipeline"]),
    )
    for first in (4, 8):
        lance.write_dataset(
            rows_of(range(first, first + 4)),
            namespace_client=stock,
            table_id=events_id,
            mode="append",
            transaction_properties=NamedRun(job_namespace="upgrade-lane", job="events").transaction_properties(author=people["pipeline"]),
        )
    stock.create_table_tag(lance_namespace.CreateTableTagRequest(id=events_id, tag=TAG, version=1))

    written = {SCRATCH: range(5), RESTORED: range(50, 53), DOOMED: range(70, 71)}
    made = {table: write_raw(stock, table, ids, author=people["pipeline"]) for table, ids in written.items()}
    scratch_ids, restored_ids = list(written[SCRATCH]), list(written[RESTORED])
    for table in (SCRATCH, RESTORED):
        pipeline.call("POST", f"/v1/table/{path(table)}/drop", json={})

    inputs = [{"table": events_id, "version": table_state(stock, EVENTS).version}]
    derived = NamedRun(job_namespace="upgrade-lane", job="daily", inputs=inputs)
    pipeline.namespace(**derived.context()).create_table(
        lance_namespace.CreateTableRequest(id=id_of(DAILY), mode="create"), encode_arrow_stream(rows_of(range(6)))
    )
    lance.write_dataset(
        rows_of(range(6, 9)),
        namespace_client=stock,
        table_id=id_of(DAILY),
        mode="append",
        transaction_properties=NamedRun(job_namespace="upgrade-lane", job="daily", inputs=inputs).transaction_properties(author=people["pipeline"]),
    )

    admin.call("POST", f"/management/v1/table/{path(EVENTS)}/access/grant", json={"user": people["reader"], "relation": "reader"})
    admin.call(
        "POST",
        f"/management/v1/projects/{PROJECT}/labels/define",
        json={"name": "tier", "scope": ["table"], "kind": "enumerated", "allowed_values": ["bronze", "silver"]},
    )
    pipeline.call("POST", f"/management/v1/table/{path(DAILY)}/labels/set", json={"name": "tier", "value": "silver"})
    pipeline.call("POST", f"/management/v1/table/{path(DAILY)}/contract/set", json=dict(CONTRACT))

    estate = waited(lambda: read_estate(pod, people=people, role=role), provenance_recorded)
    seeded = Seeded(
        people=people,
        role=role,
        scratch_uuid=made[SCRATCH],
        scratch_ids=scratch_ids,
        restored_uuid=made[RESTORED],
        restored_ids=restored_ids,
        doomed_uuid=made[DOOMED],
        estate=estate,
    )
    require(seeded_shape(seeded))
    return seeded


def write_raw(stock: lance_namespace.LanceNamespace, table: str, ids: range, *, author: str) -> str:
    """Create `table` with the rows `ids` through stock pylance, and return its uuid."""
    lance.write_dataset(
        rows_of(ids),
        namespace_client=stock,
        table_id=id_of(table),
        mode="create",
        data_storage_version="2.2",
        enable_stable_row_ids=True,
        transaction_properties=NamedRun(job_namespace="upgrade-lane", job=table.rsplit(CATALOG_DELIMITER, 1)[-1]).transaction_properties(author=author),
    )
    return table_state(stock, table).uuid


def seeded_shape(seeded: Seeded) -> list[str]:
    """What the previous release does not answer as the seed made it.

    The later phases compare with the seed's record, so anything missing from it would go unchecked.
    """
    estate, people = seeded.estate, seeded.people
    allowed = {(asked.table, asked.part): asked.allowed for asked in estate.asked}
    expected_allowed = {(EVENTS, "reader"): True, (DAILY, "analyst"): True} | dict.fromkeys(
        ((EVENTS, "analyst"), (EVENTS, "stranger"), (EVENTS, "grantee"), (DAILY, "reader"), (DAILY, "stranger"), (DAILY, "grantee")), False
    )
    # Each item: what the previous release read, and what the seed made.
    shape: dict[str, tuple[object, object]] = {
        "events versions": (estate.tables[EVENTS].versions, [1, 2, 3]),
        "events tag": (estate.tables[EVENTS].tags, {TAG: 1}),
        "events rows": (estate.tables[EVENTS].ids, list(range(12))),
        "daily rows": (estate.tables[DAILY].ids, list(range(9))),
        "listed tables": (estate.listed, {RAW: ["doomed", "events"], CURATED: ["daily"]}),
        "access answers": (allowed, expected_allowed),
        "role's assignees": (estate.assignees, [f"user:{people['analyst']}"]),
        "labels": (estate.labels, {"tier": "silver"}),
        "contract": (estate.contract, dict(CONTRACT)),
        "versions whose provenance names an input": (sorted(v for v, answer in estate.provenance.items() if answer.get("inputs")), [1, 2]),
        "upstream tables": ([table["uuid"] for table in estate.upstream["tables"]], [estate.tables[EVENTS].uuid]),
        "trash": (sorted(str(entry["uuid"]) for entry in estate.trash), sorted([seeded.scratch_uuid, seeded.restored_uuid])),
        "reader rung": (sorted(reader_rung(estate, people)), sorted({*reader_rung(estate, people), READ})),
        "direct reader's actions on the namespace above": (actions_of(estate, f"namespace {RAW}", people["reader"]), [PARENT_ACTION]),
    }
    return [f"seed: the {what} read back {read!r}, not what the seed made, {made!r}" for what, (read, made) in shape.items() if read != made]


def write_through(pod: Pod, *, label: str, first: int, people: dict[str, str], granted: str) -> PodWrite:
    """Through `pod`, insert four rows into `EVENTS` and make the grantee a reader of `granted`."""
    ids = list(range(first, first + 4))
    inserted = pod.pipeline.namespace().insert_into_table(
        lance_namespace.InsertIntoTableRequest(id=id_of(EVENTS), mode="append"), encode_arrow_stream(rows_of(range(first, first + 4)))
    )
    pod.admin.call("POST", f"/management/v1/table/{path(granted)}/access/grant", json={"user": people["grantee"], "relation": "reader"})
    return PodWrite(pod=label, version=int(inserted.version or 0), ids=ids, granted=granted)


def read_the_write(pod: Pod, write: PodWrite, *, label: str, people: dict[str, str]) -> list[str]:
    """What `pod` does not see of `write`, which the other pod made."""
    found: list[str] = []
    state = table_state(pod.pipeline.namespace(), EVENTS)
    if not set(write.ids) <= set(state.ids) or write.version not in state.versions:
        found.append(f"{label} pod does not read the {write.pod} pod's insert (rows {write.ids} at version {write.version}): it reads {state}")
    check = pod.admin.call("POST", f"/management/v1/table/{path(write.granted)}/access/check", json={"user": people["grantee"], "relation": READ})
    if not check["allowed"]:
        found.append(f"{label} pod does not read the {write.pod} pod's grant of reader on {write.granted} to carol")
    return found


def commit_run(pod: Pod, *, label: str, first: int, input_version: int, people: dict[str, str]) -> RunCommit:
    """Append three rows to `DAILY` through `pod`, in a commit that names its run and `EVENTS` as the run's input."""
    ids = range(first, first + 3)
    run = NamedRun(job_namespace="upgrade-lane", job=f"daily-{label}", inputs=[{"table": id_of(EVENTS), "version": input_version}])
    dataset = lance.write_dataset(
        rows_of(ids),
        namespace_client=pod.pipeline.namespace(),
        table_id=id_of(DAILY),
        mode="append",
        transaction_properties=run.transaction_properties(author=people["pipeline"]),
    )
    return RunCommit(pod=label, version=int(dataset.version), ids=list(ids), run_id=run.run_id, input_version=input_version)


def read_the_provenance(pod: Pod, commit: RunCommit, *, label: str, events_uuid: str) -> list[str]:
    """A line if `pod` does not answer the provenance of `commit` with its run and its one input."""
    answer = pod.admin.call("GET", f"/management/v1/table/{path(DAILY)}/provenance", params={"version": commit.version})
    named = [(str(entry["uuid"]), int(entry["version"])) for entry in answer.get("inputs") or []]
    if answer.get("run_id") == commit.run_id and named == [(events_uuid, commit.input_version)]:
        return []
    return [
        f"{label} pod answers the provenance of the {commit.pod} pod's commit v{commit.version} as run {answer.get('run_id')!r} reading {named}, "
        f"not run {commit.run_id} reading {EVENTS} ({events_uuid}) at v{commit.input_version}"
    ]


def read_the_link(pod: Pod, commit: RunCommit, *, label: str) -> list[str]:
    """A line if `pod` does not name `commit` on the link from `EVENTS` upstream of `DAILY`.

    A link carries only the latest commit that made it, so `commit` must be the latest.
    """
    links = [
        (link["commit"].get("version"), link["commit"].get("run_id"), link["commit"].get("input_version"))
        for link in pod.admin.call("GET", f"/management/v1/table/{path(DAILY)}/upstream")["links"]
        if link.get("commit")
    ]
    if (commit.version, commit.run_id, commit.input_version) in links:
        return []
    return [
        f"{label} pod's upstream of {DAILY} names no link from the {commit.pod} pod's commit v{commit.version} (run {commit.run_id}, input v{commit.input_version}): {links}"
    ]


def read_the_run(pod: Pod, commit: RunCommit, *, label: str, events_uuid: str) -> list[str]:
    """What `pod` still does not answer about `commit`, the latest to `DAILY`, after `RUN_READ_SECONDS` of asking."""
    deadline = time.monotonic() + RUN_READ_SECONDS
    while True:
        found = [*read_the_provenance(pod, commit, label=label, events_uuid=events_uuid), *read_the_link(pod, commit, label=label)]
        if not found or time.monotonic() > deadline:
            return found
        time.sleep(2)


def move_the_trash(pod: Pod) -> None:
    """Through `pod`, undrop `RESTORED` and drop `DOOMED`."""
    pod.admin.call("POST", f"/management/v1/table/{path(RESTORED)}/undrop", json={})
    pod.pipeline.call("POST", f"/v1/table/{path(DOOMED)}/drop", json={})


def read_the_moves(pod: Pod, record: Seeded, *, label: str) -> list[str]:
    """What `pod` answers differently from what the other pod's undrop and drop left."""
    stock = pod.pipeline.namespace()
    restored = table_state(stock, RESTORED)
    trash = sorted(str(entry["uuid"]) for entry in pod.admin.call("GET", f"/management/v1/warehouses/{PROJECT}/trash")["objects"])
    listed = sorted(stock.list_tables(lance_namespace.ListTablesRequest(id=id_of(RAW))).tables)
    read = {
        "the undropped table's uuid and rows": ((restored.uuid, restored.ids), (record.restored_uuid, record.restored_ids)),
        "the trash": (trash, sorted([record.scratch_uuid, record.doomed_uuid])),
        "the tables listed in the raw namespace": (listed, ["events", "restored"]),
    }
    return [
        f"{label} pod reads {what} after the other pod's undrop and drop as {got!r}, not {wanted!r}" for what, (got, wanted) in read.items() if got != wanted
    ]


def after_writes(record: Seeded, written: Written, read: Estate) -> Estate:
    """What a pod should answer once both pods have written, worked out from the seed's record.

    The grants, the new versions' provenance, the upstream links and the trash are copied from `read`, so comparing the
    result with `read` proves nothing about them. `added_grants`, `read_the_run` and `read_the_moves` check those.
    """
    seeded = record.estate
    events, daily = seeded.tables[EVENTS], seeded.tables[DAILY]
    runs = (written.old_run, written.new_run)
    tables = seeded.tables | {
        EVENTS: events.model_copy(
            update={
                "version": written.new.version,
                "versions": sorted({*events.versions, written.old.version, written.new.version}),
                "ids": sorted([*events.ids, *written.old.ids, *written.new.ids]),
            }
        ),
        DAILY: daily.model_copy(
            update={
                "version": written.new_run.version,
                "versions": sorted({*daily.versions, *(run.version for run in runs)}),
                "ids": sorted([*daily.ids, *(row for run in runs for row in run.ids)]),
            }
        ),
    }
    granted = {written.old.granted, written.new.granted}
    asked = [asked.model_copy(update={"allowed": True}) if asked.part == "grantee" and asked.table in granted else asked for asked in seeded.asked]
    return seeded.model_copy(
        update={
            "tables": tables,
            "asked": asked,
            "listed": seeded.listed | {RAW: ["events", "restored"]},
            "grants": read.grants,
            "provenance": seeded.provenance | {run.version: read.provenance.get(run.version, {}) for run in runs},
            "upstream": read.upstream,
            "trash": read.trash,
        }
    )


def holders(estate: Estate) -> set[tuple[str, str]]:
    """Each `<kind> <name> <action>` with each user who may take it."""
    return {(key, user) for key, users in estate.grants.items() for user in users}


def actions_of(estate: Estate, obj: str, user: str) -> list[str]:
    """The actions `user` may take on `obj`, a `<kind> <name>`, sorted."""
    return sorted(key.removeprefix(f"{obj} ") for key, holder in holders(estate) if holder == user and key.startswith(f"{obj} "))


def reader_rung(estate: Estate, people: dict[str, str]) -> set[str]:
    """The actions a direct `reader` grant on a table gives, read off the seed's own grant on `EVENTS`."""
    return set(actions_of(estate, f"table {EVENTS}", people["reader"]))


def added_grants(seeded: Estate, read: Estate, *, written: Sequence[PodWrite], people: dict[str, str], where: str) -> list[str]:
    """Who gained or lost an action since the seed, other than by the grants in `written`.

    A `reader` grant on a table gives its actions there and `PARENT_ACTION` on the namespace above.
    """
    grantee, rung = people["grantee"], reader_rung(seeded, people)
    given = {(f"table {write.granted} {action}", grantee) for write in written for action in rung} | {
        (f"namespace {write.granted.rsplit(CATALOG_DELIMITER, 1)[0]} {PARENT_ACTION}", grantee) for write in written
    }
    before, now = holders(seeded), holders(read)
    added = now - before
    return [
        *(f"{where}: {user} lost {key}" for key, user in sorted(before - now)),
        *(f"{where}: {user} gained {key}, which no grant of the rollout gives" for key, user in sorted(added - given)),
        *(f"{where}: {user} did not gain {key}, which a grant of the rollout gives" for key, user in sorted(given - added)),
    ]


def both(dex: str, *, old: str, new: str, record: Seeded) -> Written:
    """Write through a pod of each release while both serve the new schema, and read each write through the other.

    Only the new pod undrops and drops a table. At the end both must answer alike about everything, except who may take an
    action that only one release defines.
    """
    bearers = signed_in(dex)
    pods = {"old": Pod(old, bearers), "new": Pod(new, bearers)}
    people = record.people
    events_uuid = record.estate.tables[EVENTS].uuid
    shared = partial(shared_actions, previous=record.estate)
    seeded = {"old": record.estate, "new": shared(record.estate)}

    def answers() -> dict[str, Estate]:
        return {label: read_estate(pod, people=people, role=record.role) for label, pod in pods.items()}

    first = answers()
    require([*differences(seeded["old"], first["old"], "old pod"), *differences(seeded["new"], shared(first["new"]), "new pod")])

    by_old = write_through(pods["old"], label="old", first=100, people=people, granted=DAILY)
    require(read_the_write(pods["new"], by_old, label="new", people=people))
    by_new = write_through(pods["new"], label="new", first=200, people=people, granted=EVENTS)
    require(read_the_write(pods["old"], by_new, label="old", people=people))

    old_run = commit_run(pods["old"], label="old", first=300, input_version=by_old.version, people=people)
    require(read_the_run(pods["new"], old_run, label="new", events_uuid=events_uuid))
    new_run = commit_run(pods["new"], label="new", first=400, input_version=by_new.version, people=people)
    require(read_the_run(pods["old"], new_run, label="old", events_uuid=events_uuid))

    move_the_trash(pods["new"])
    require(read_the_moves(pods["old"], record, label="old"))

    last = answers()
    written = Written(old=by_old, new=by_new, old_run=old_run, new_run=new_run, estate=last["new"])
    found = differences(shared(last["old"]), shared(last["new"]), "the new pod against the old pod, after both wrote")
    for label, estate in {"old": last["old"], "new": shared(last["new"])}.items():
        found += differences(after_writes(record, written, estate), estate, f"{label} pod, after both wrote")
        found += added_grants(seeded[label], estate, written=(by_old, by_new), people=people, where=f"{label} pod")
        found += [line for run in (old_run, new_run) for line in read_the_provenance(pods[label], run, label=label, events_uuid=events_uuid)]
        found += read_the_link(pods[label], new_run, label=label)
    require(found)
    return written


def verify(dex: str, catalog: str, *, record: Seeded, written: Written, declaration: Path) -> list[str]:
    """Read everything back once only the new release runs, and undrop the table the seed dropped.

    Every authorization tuple that `declaration` asks for must still be held. Returns the lines to print.
    """
    pod = Pod(catalog, signed_in(dex))
    estate = read_estate(pod, people=record.people, role=record.role)
    require(differences(written.estate, estate, "after the rollout"))

    trashed = [entry for entry in estate.trash if entry["uuid"] == record.scratch_uuid]
    pod.admin.call("POST", f"/management/v1/table/{path(SCRATCH)}/undrop", json={})
    restored = table_state(pod.pipeline.namespace(), SCRATCH)
    left = pod.admin.call("GET", f"/management/v1/warehouses/{PROJECT}/trash")["objects"]
    declared = Declaration.model_validate_json(declaration.read_text(encoding="utf-8")).tuples(root=ESTATE_ROOT, estate_warehouse=ESTATE_WAREHOUSE)
    held = {obj: tuples_on(pod.admin, obj) for obj in sorted({tup.object for tup in declared})}
    missing = sorted(f"{tup.user} {tup.relation} {tup.object}" for tup in declared if (tup.user, tup.relation) not in held[tup.object])
    require(
        [
            *([f"the trashed {SCRATCH} ({record.scratch_uuid}) is not in the trash after the rollout"] if len(trashed) != 1 else []),
            *([f"the undropped {SCRATCH} answers uuid {restored.uuid}, not {record.scratch_uuid}"] if restored.uuid != record.scratch_uuid else []),
            *([f"the undropped {SCRATCH} reads rows {restored.ids}, not {record.scratch_ids}"] if restored.ids != record.scratch_ids else []),
            *([f"the trash still lists {SCRATCH} after its undrop: {left}"] if any(entry["uuid"] == record.scratch_uuid for entry in left) else []),
            *(f"the estate declaration's tuple is not held after the upgrade: {line}" for line in missing),
        ]
    )
    return [
        f"tables {', '.join(f'{name} v{state.version} ({len(state.ids)} rows)' for name, state in estate.tables.items())}",
        f"the trashed {SCRATCH} undropped with its {len(restored.ids)} rows and uuid",
        f"{len(declared)} declared estate tuples held",
    ]


def tuples_on(admin: Caller, obj: str) -> list[tuple[str, str]]:
    """Every `(user, relation)` the authorization store holds on `obj`."""
    found: list[tuple[str, str]] = []
    params = {"object": obj}
    while True:
        page = admin.call("GET", "/management/v1/access/tuples", params=params)
        found += [(str(held["user"]), str(held["relation"])) for held in page["tuples"]]
        if not page.get("continuation"):
            return sorted(found)
        params["continuation"] = str(page["continuation"])


#: The audit's log line is one of these messages and then these fields in this order, each written as `<name>=<repr>`.
#: `maintenance.services.audit` sets the fields, and `lakehouse.process.log_handler` writes them.
AUDIT_EVENTS: Final = ("reconcile_clean", "reconcile_drift")
AUDIT_EXTRAS: Final = ("total", "counts", "unavailable", "skipped", "incomplete", "findings")


class AuditReport(_Record):
    """What one audit logged about drift."""

    event: str
    total: int
    counts: dict[str, int]
    unavailable: list[str]
    incomplete: list[str]
    #: For each category of drift, what was found adrift.
    findings: dict[str, list[str]]


def literal_at(line: str, start: int) -> tuple[Any, int]:
    """The Python literal at `start` in `line`, and where it ends.

    A value may hold spaces, so the span grows from space to space until it parses.
    """
    end = start
    while True:
        end = line.find(" ", end + 1)
        span = line[start:] if end < 0 else line[start:end]
        try:
            return ast.literal_eval(span), len(line) if end < 0 else end
        except ValueError, SyntaxError:
            if end < 0:
                raise ValueError(f"no literal at {start} in {line[:300]}") from None


def audit_report(line: str) -> AuditReport:
    """The report in an audit's log line.

    Raises:
        ValueError: `line` is not an audit report.
    """
    event = next((name for name in AUDIT_EVENTS if f" {name} total=" in line), None)
    if event is None:
        raise ValueError(f"not an audit report: {line[:300]}")
    values: dict[str, Any] = {}
    at = line.index(f" {event} ") + len(event) + 1
    for name in AUDIT_EXTRAS:
        prefix = f" {name}="
        if not line.startswith(prefix, at):
            raise ValueError(f"the audit report has no {name} where its extras put it: {line[:300]}")
        values[name], at = literal_at(line, at + len(prefix))
    return AuditReport.model_validate({"event": event, **values})


def findings_of(report: AuditReport) -> list[str]:
    """One `<category>: <identity>` line for each finding."""
    return [f"{category}: {identity}" for category, identities in report.findings.items() for identity in identities]


def audits(before: str, during: str, after: str) -> list[str]:
    """Fail when a later audit reports something that the audit after the seed did not.

    `during` is the previous release's audit on the new schema, and `after` the new release's. Returns the lines to print.
    """
    was = audit_report(before)
    reports = {"the previous image's audit on the new schema": audit_report(during), "this tree's audit after the upgrade": audit_report(after)}
    require(
        [
            f"{which} reports {what} the audit after the seed did not: {sorted(set(new) - set(old))}"
            for which, now in reports.items()
            for what, old, new in (
                ("findings", findings_of(was), findings_of(now)),
                ("unavailable categories", was.unavailable, now.unavailable),
                ("incomplete sources", was.incomplete, now.incomplete),
            )
            if not set(new) <= set(old)
        ]
    )
    return [f"{which}: {report.event} total={report.total} findings={report.findings}" for which, report in {"after the seed": was, **reports}.items()]


def main(argv: Sequence[str] | None = None) -> int:
    """Run one phase, and return the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    phases = parser.add_subparsers(dest="phase", required=True)
    seeding = phases.add_parser("seed")
    seeding.add_argument("--dex", required=True)
    seeding.add_argument("--catalog", required=True)
    seeding.add_argument("--record", type=Path, required=True)
    rolling = phases.add_parser("both")
    rolling.add_argument("--dex", required=True)
    rolling.add_argument("--old", required=True)
    rolling.add_argument("--new", required=True)
    rolling.add_argument("--record", type=Path, required=True)
    rolling.add_argument("--written", type=Path, required=True)
    verifying = phases.add_parser("verify")
    verifying.add_argument("--dex", required=True)
    verifying.add_argument("--catalog", required=True)
    verifying.add_argument("--record", type=Path, required=True)
    verifying.add_argument("--written", type=Path, required=True)
    verifying.add_argument("--declaration", type=Path, required=True)
    auditing = phases.add_parser("audits")
    auditing.add_argument("--before", type=Path, required=True)
    auditing.add_argument("--during", type=Path, required=True)
    auditing.add_argument("--after", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        match args.phase:
            case "seed":
                record = seed(args.dex, args.catalog)
                args.record.write_text(record.model_dump_json(indent=2), encoding="utf-8")
                said = [f"seeded {', '.join(f'{n} v{s.version} ({len(s.ids)} rows)' for n, s in record.estate.tables.items())}, {SCRATCH} in the trash"]
            case "both":
                record = Seeded.model_validate_json(args.record.read_text(encoding="utf-8"))
                written = both(args.dex, old=args.old, new=args.new, record=record)
                args.written.write_text(written.model_dump_json(indent=2), encoding="utf-8")
                said = [
                    f"the old pod's insert (v{written.old.version}) read through the new pod, the new pod's (v{written.new.version}) through the old",
                    f"the old pod's run-naming commit ({DAILY} v{written.old_run.version}) and the new pod's (v{written.new_run.version}) answer their run and input on the other pod",
                    f"the new pod's undrop of {RESTORED} and drop of {DOOMED} read back on the old pod",
                    "both pods read the seeded estate, each other's grant, and the whole estate alike after both wrote",
                    f"actions only one release defines, not compared: {', '.join(unshared_actions(record.estate, written.estate)) or 'none'}",
                ]
            case "verify":
                record = Seeded.model_validate_json(args.record.read_text(encoding="utf-8"))
                written = Written.model_validate_json(args.written.read_text(encoding="utf-8"))
                said = verify(args.dex, args.catalog, record=record, written=written, declaration=args.declaration)
            case _:
                said = audits(*(file.read_text(encoding="utf-8") for file in (args.before, args.during, args.after)))
    except (DifferenceError, DoorError, ValueError) as failed:
        print(f"FAILED {args.phase}:\n{failed}", file=sys.stderr)
        return 1
    print("\n".join(f"{args.phase}: {line}" for line in said))
    return 0


if __name__ == "__main__":
    sys.exit(main())
