#!/usr/bin/env python3
"""Seed the demo estate through the catalog's API, and read back that every object is there.

    kubectl port-forward svc/rask-catalog 2333:2333
    uv run python scripts/seed_estate.py --dry-run
    uv run python scripts/seed_estate.py --token-file <a file holding the Dex id_token, readable by you alone>
    uv run python scripts/seed_estate.py --map alice=<principal> --map bob=<principal>

OpenFGA stores a grant whether or not its object exists, so the grants go last, and one whose object failed is skipped.
A second run is safe. It exits 1 when a step failed or the read-back lacks an object.

The estate follows `lakehouse/governed/auth/model.fga.yaml`, with names the catalog accepts. This file names a table or
namespace by its path and a role as `role:<project>/<name>`, and each is resolved to the catalog's uuid when it is sent.

`SEED_CATALOG_URL` sets the default catalog. The token comes from a file because other processes of the same user can
read an argument or the environment. Without one no token is sent, for a stack with auth off.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field

from lakehouse.naming import CATALOG_DELIMITER


CATALOG_URL = os.environ.get("SEED_CATALOG_URL", "http://127.0.0.1:2333")

#: `dex~` and the userID each has in `deploy/fixtures/dex/chart/values.yaml`. Any other id grants to nobody.
DEX_PRINCIPALS: Final = frozendict(
    {
        "alice": "dex~08a8684b-db88-4b73-90a9-3cd1661f5466",
        "bob": "dex~1b6e2f5a-7c4d-4e9b-9f1a-2d3c4b5a6e7f",
    }
)

#: The identity provider of the names Dex does not have. Nobody can sign in as one of them.
DEMO_IDP = "demo"

#: Status to the outcome and the words printed for it. A warehouse's create does not get this one, since its 409 can mean
#: that the id or the bucket is another warehouse's.
CONVERGED: Final = frozendict({409: ("converged", "already exists")})
#: The role and grant doors answer 406 on a stack with authorization off.
FGA_OFF: Final = frozendict({406: ("skipped", "authorization is off — no tuple store to seed")})
ROLE_CREATE: Final = CONVERGED | FGA_OFF


class Namespace(BaseModel):
    """A namespace, by its name inside its warehouse, and its tables."""

    model_config = ConfigDict(frozen=True)

    name: str
    tables: tuple[str, ...] = ()


class Warehouse(BaseModel):
    """A warehouse. The catalog names its bucket after the id when `bucket` is unset."""

    model_config = ConfigDict(frozen=True)

    id: str
    namespaces: tuple[Namespace, ...] = ()
    bucket: str | None = None


class Role(BaseModel):
    """A project's role and who holds it, each `user:<name>` or `role:<project>/<name>`."""

    model_config = ConfigDict(frozen=True)

    name: str
    assignees: tuple[str, ...] = ()


class Project(BaseModel):
    """A project, its warehouses and its roles."""

    model_config = ConfigDict(frozen=True)

    id: str
    warehouses: tuple[Warehouse, ...] = ()
    roles: tuple[Role, ...] = ()


class Grant(BaseModel):
    """One OpenFGA tuple. It names a table or namespace by its path, such as `table:acme$served$catalog`."""

    model_config = ConfigDict(frozen=True)

    user: str
    relation: str
    object: str


class Estate(BaseModel):
    """Everything to seed."""

    model_config = ConfigDict(frozen=True)

    projects: tuple[Project, ...]
    grants: tuple[Grant, ...] = ()


DEMO_ESTATE = Estate(
    projects=(
        Project(
            id="acme",
            # The seed runs as alice, and the catalog lets nobody assign a role to themselves. She administers each project
            # because she created it.
            roles=(Role(name="admins", assignees=("user:bob",)), Role(name="stewards", assignees=("user:carol",))),
            warehouses=(
                Warehouse(
                    id="acme",
                    bucket="acme-bucket",
                    namespaces=(
                        Namespace(name="raw"),
                        Namespace(name="cleaned", tables=("features",)),
                        Namespace(name="served", tables=("catalog",)),
                    ),
                ),
            ),
        ),
        Project(id="research", roles=(Role(name="admins", assignees=("user:bob",)),), warehouses=(Warehouse(id="research", bucket="research-bucket"),)),
        Project(
            id="beta",
            roles=(Role(name="admins", assignees=("user:frank",)),),
            warehouses=(
                Warehouse(
                    id="beta",
                    bucket="beta-bucket",
                    # Managed access is shown here because it changes who may grant in the whole warehouse.
                    namespaces=(Namespace(name="locked", tables=("records",)),),
                ),
            ),
        ),
    ),
    grants=(
        Grant(user="role:acme/admins#assignee", relation="admin", object="project:acme"),
        Grant(user="role:research/admins#assignee", relation="admin", object="project:research"),
        Grant(user="role:beta/admins#assignee", relation="admin", object="project:beta"),
        # dave writes in every namespace of the warehouse.
        Grant(user="user:dave", relation="writer", object="warehouse:acme"),
        # Add no read grant for a client's own service account: a client that calls as itself for visitors who are not
        # signed in would show them whatever that account may read.
        # carol classifies served through her role alone, and reads the whole warehouse.
        Grant(user="role:acme/stewards#assignee", relation="classifier", object="namespace:acme$served"),
        Grant(user="user:carol", relation="reader", object="warehouse:acme"),
        # gina belongs to the project and may read no data.
        Grant(user="user:gina", relation="member", object="project:acme"),
        # ivan reads one table. He sees the namespace, warehouse and project above it, and no other namespace.
        Grant(user="user:ivan", relation="reader", object="table:acme$served$catalog"),
        # judy manages who has access and may read no data.
        Grant(user="user:judy", relation="manage_grants", object="warehouse:acme"),
        # kevin writes, and may pass on the access he holds.
        Grant(user="user:kevin", relation="writer", object="namespace:acme$cleaned"),
        Grant(user="user:kevin", relation="pass_grants", object="namespace:acme$cleaned"),
        # leo may pass on access and holds none, so he can grant nothing.
        Grant(user="user:leo", relation="pass_grants", object="namespace:acme$cleaned"),
        # This turns managed access on. It gives nobody access: `user:*` is how the model stores the switch.
        Grant(user="user:*", relation="managed_access", object="warehouse:beta"),
        # Under managed access mona owns the namespace and still cannot grant on it. nora can.
        Grant(user="user:mona", relation="owner", object="namespace:beta$locked"),
        Grant(user="user:nora", relation="manage_grants", object="warehouse:beta"),
    ),
)


class Step(BaseModel):
    """One HTTP call.

    `key` is the object it creates, and `parents` are the objects that must exist first. It is skipped when a parent
    failed.
    """

    model_config = ConfigDict(frozen=True)

    layer: str
    label: str
    method: str
    path: str
    body: dict[str, object] | None = None
    key: str | None = None
    parents: tuple[str, ...] = ()
    tolerate: Mapping[int, tuple[str, str]] = Field(default_factory=dict)


def remap_subject(subject: str, principals: Mapping[str, str]) -> str:
    """The principal `user:<name>` stands for, `demo~<name>` when `principals` lacks the name. Any other subject is kept."""
    if not subject.startswith("user:") or subject == "user:*":
        return subject
    name = subject.removeprefix("user:")
    return principals.get(name, f"{DEMO_IDP}~{name}")


_ROLE_REF = re.compile(r"role:([a-z0-9][a-z0-9-]*)/([^#/{}]+)")


def role_ref(project: str, name: str) -> str:
    return f"role:{project}/{name}"


def _warehouse_pairs(estate: Estate) -> list[tuple[Project, Warehouse]]:
    return [(project, warehouse) for project in estate.projects for warehouse in project.warehouses]


def _namespace_pairs(estate: Estate) -> list[tuple[Warehouse, Namespace]]:
    return [(warehouse, namespace) for _, warehouse in _warehouse_pairs(estate) for namespace in warehouse.namespaces]


def _table_pairs(estate: Estate) -> list[tuple[Warehouse, Namespace, str]]:
    return [(warehouse, namespace, table) for warehouse, namespace in _namespace_pairs(estate) for table in namespace.tables]


def namespace_id(warehouse: Warehouse, namespace: Namespace) -> str:
    return f"{warehouse.id}{CATALOG_DELIMITER}{namespace.name}"


def _warehouse_body(project: Project, warehouse: Warehouse) -> dict[str, object]:
    body: dict[str, object] = {"id": warehouse.id, "project": project.id}
    if warehouse.bucket:
        body["bucket"] = warehouse.bucket
    return body


def plan(estate: Estate, principals: Mapping[str, str]) -> list[Step]:
    """The calls that make the estate, in order: projects, warehouses, namespaces, tables, roles, assignees, grants."""
    steps: list[Step] = [
        Step(
            layer="project",
            label=f"project {project.id}",
            method="POST",
            path="/management/v1/projects",
            body={"id": project.id},
            key=f"project:{project.id}",
        )
        for project in estate.projects
    ]
    steps.extend(
        Step(
            layer="warehouse",
            label=f"warehouse {warehouse.id} (project {project.id})",
            method="POST",
            path="/management/v1/warehouses",
            body=_warehouse_body(project, warehouse),
            key=f"warehouse:{warehouse.id}",
            parents=(f"project:{project.id}",),
        )
        for project, warehouse in _warehouse_pairs(estate)
    )
    steps.extend(
        Step(
            layer="namespace",
            label=f"namespace {namespace_id(warehouse, namespace)}",
            method="POST",
            path=f"/v1/namespace/{namespace_id(warehouse, namespace)}/create",
            body={"id": [warehouse.id, namespace.name]},
            key=f"namespace:{namespace_id(warehouse, namespace)}",
            parents=(f"warehouse:{warehouse.id}",),
            tolerate=CONVERGED,
        )
        for warehouse, namespace in _namespace_pairs(estate)
    )
    steps.extend(
        Step(
            layer="table",
            label=f"table {namespace_id(warehouse, namespace)}{CATALOG_DELIMITER}{table}",
            method="POST",
            # `declare` takes JSON and makes an empty table. `create` wants an Arrow stream.
            path=f"/v1/table/{namespace_id(warehouse, namespace)}{CATALOG_DELIMITER}{table}/declare",
            body={"id": [warehouse.id, namespace.name, table]},
            key=f"table:{namespace_id(warehouse, namespace)}{CATALOG_DELIMITER}{table}",
            parents=(f"namespace:{namespace_id(warehouse, namespace)}",),
            tolerate=CONVERGED,
        )
        for warehouse, namespace, table in _table_pairs(estate)
    )
    steps.extend(
        Step(
            layer="role",
            label=f"role {role.name} (project {project.id})",
            method="POST",
            path=f"/management/v1/projects/{project.id}/roles",
            body={"name": role.name},
            key=role_ref(project.id, role.name),
            parents=(f"project:{project.id}",),
            tolerate=ROLE_CREATE,
        )
        for project in estate.projects
        for role in project.roles
    )
    steps.extend(
        Step(
            layer="assignee",
            label=f"role {role.name} (project {project.id}) #assignee @ {remap_subject(assignee, principals)}",
            method="PUT",
            # `_with_roles_resolved` puts the role's uuid in the braces.
            path=f"/management/v1/projects/{project.id}/roles/{{{role_ref(project.id, role.name)}}}/assignees",
            body={"user": remap_subject(assignee, principals)},
            parents=(role_ref(project.id, role.name),),
        )
        for project in estate.projects
        for role in project.roles
        for assignee in role.assignees
    )
    planned = {step.key for step in steps}
    for grant in estate.grants:
        user = remap_subject(grant.user, principals)
        steps.append(
            Step(
                layer="grant",
                label=f"{grant.object} #{grant.relation} @ {user}",
                method="POST",
                path="/management/v1/access/tuples",
                body={"user": user, "relation": grant.relation, "object": grant.object},
                # The object and the role it names, when this run creates them.
                parents=tuple(named for named in (grant.object, user.partition("#")[0]) if named in planned),
                tolerate=FGA_OFF,
            )
        )
    return steps


class Outcome(BaseModel):
    """What became of a step. `state` is `created`, `converged`, `skipped` or `failed`."""

    model_config = ConfigDict(frozen=True)

    step: Step
    state: str
    note: str = ""


def problem(response: httpx.Response) -> str:
    """A refusal as one line, such as `PermissionDeniedError [code 15]: can_create_namespace required on warehouse:acme`."""
    try:
        body = response.json()
    except ValueError:
        return (response.text or "").strip()[:400] or "<empty body>"
    if not isinstance(body, dict):
        return json.dumps(body)[:400]
    title = str(body.get("title") or "")
    detail = str(body.get("detail") or body.get("error") or "")
    if errors := body.get("errors"):
        # A validation failure lists its fields here and has no `detail`.
        detail = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errors if isinstance(e, dict))
    code = body.get("code")
    head = f"{title} [code {code}]" if code is not None and title else title
    if head and detail:
        return f"{head}: {detail}"
    return detail or head or json.dumps(body)[:400]


def seed(http: httpx.Client, steps: Sequence[Step]) -> list[Outcome]:
    """Send every step in order, printing a line for each. A failure skips the steps that depend on it."""
    outcomes: list[Outcome] = []
    blocked: set[str] = set()
    role_ids: dict[str, str] = {}
    layer = ""
    for step in steps:
        if step.layer != layer:
            layer = step.layer
            print(f"\n== {layer}s")
        if missing := [parent for parent in step.parents if parent in blocked]:
            note = f"its parent {', '.join(missing)} did not land"
            print(f"  -  {step.label}: skipped, {note}")
            outcomes.append(Outcome(step=step, state="skipped", note=note))
            if step.key is not None:
                blocked.add(step.key)
            continue
        outcome, blocks = _send(http, step, role_ids)
        outcomes.append(outcome)
        if blocks and outcome.step.key is not None:
            blocked.add(outcome.step.key)
    return outcomes


def _send(http: httpx.Client, step: Step, role_ids: dict[str, str]) -> tuple[Outcome, bool]:
    """Send one step. Returns its outcome and whether the steps that depend on it are skipped."""
    step, unresolved = _with_roles_resolved(http, step, role_ids)
    body, unresolved = (None, unresolved) if unresolved else _governed_body(http, step)
    if unresolved:
        print(f"  !! {step.label}: {unresolved}", file=sys.stderr)
        return Outcome(step=step, state="failed", note=unresolved), False
    try:
        response = http.request(step.method, step.path, json=body)
    except httpx.HTTPError as exc:
        note = f"{type(exc).__name__}: {exc}"
        print(f"  !! {step.label}: {note}", file=sys.stderr)
        return Outcome(step=step, state="failed", note=note), True
    if response.is_success:
        print(f"  +  {step.label}")
        return Outcome(step=step, state="created"), False
    note = problem(response)
    tolerated = step.tolerate.get(response.status_code)
    if tolerated is not None:
        state, word = tolerated
        print(f"  =  {step.label}: {word} ({note})")
        return Outcome(step=step, state=state, note=note), state == "skipped"
    note = f"HTTP {response.status_code} {note}"
    print(f"  !! {step.label}: {note}", file=sys.stderr)
    return Outcome(step=step, state="failed", note=note), True


def _role_id(http: httpx.Client, ref: str, role_ids: dict[str, str]) -> tuple[str | None, str]:
    """The uuid of the role `role:<project>/<name>`, or `None` and why it was not found."""
    if ref in role_ids:
        return role_ids[ref], ""
    matched = _ROLE_REF.fullmatch(ref)
    if matched is None:
        return None, f"{ref} names no role"
    project, name = matched.groups()
    payload, note = _read(http, f"/management/v1/projects/{project}/roles")
    for role in (_as_record(item) for item in _as_list(_as_record(payload).get("roles"))):
        if role.get("name") == name and isinstance(role.get("id"), str):
            role_ids[ref] = str(role["id"])
            return role_ids[ref], ""
    return None, note or f"project {project} holds no role {name!r}"


def _with_roles_resolved(http: httpx.Client, step: Step, role_ids: dict[str, str]) -> tuple[Step, str]:
    """`step` with uuids for its role names, and a note when one was not found.

    `{role:<project>/<name>}` in the path becomes the bare uuid, and a role name in the body becomes `role:<uuid>`.
    """
    path, body = step.path, step.body
    for ref in {m.group(0) for m in _ROLE_REF.finditer(path)}:
        role_id, note = _role_id(http, ref, role_ids)
        if role_id is None:
            return step, f"could not resolve {ref}: {note}"
        path = path.replace(f"{{{ref}}}", role_id)
    if body is not None:
        resolved, note = _body_with_roles_resolved(http, body, role_ids)
        if note:
            return step, note
        body = resolved
    return step.model_copy(update={"path": path, "body": body}), ""


def _body_with_roles_resolved(http: httpx.Client, body: dict[str, object], role_ids: dict[str, str]) -> tuple[dict[str, object], str]:
    resolved: dict[str, object] = {}
    for field, value in body.items():
        if isinstance(value, str) and (matched := _ROLE_REF.match(value)) is not None:
            role_id, note = _role_id(http, matched.group(0), role_ids)
            if role_id is None:
                return resolved, f"could not resolve {matched.group(0)}: {note}"
            value = f"role:{role_id}{value[matched.end() :]}"
        resolved[field] = value
    return resolved, ""


#: The types OpenFGA knows by the catalog's uuid (ADR 0173).
_UUID_KEYED = ("table", "namespace")


def _governed_body(http: httpx.Client, step: Step) -> tuple[dict[str, object] | None, str]:
    """The step's body, with the uuid of the table or namespace it grants on, or `None` and why it was not found."""
    obj = step.body.get("object") if step.layer == "grant" and step.body is not None else None
    kind, _, name = obj.partition(":") if isinstance(obj, str) else ("", "", "")
    if kind not in _UUID_KEYED or step.body is None:
        return step.body, ""
    payload: dict[str, object] = {"vend_credentials": False} if kind == "table" else {}
    try:
        response = http.post(f"/v1/{kind}/{name}/describe", json=payload)
    except httpx.HTTPError as exc:
        return None, f"could not resolve {obj} to its uuid: {type(exc).__name__}: {exc}"
    if not response.is_success:
        return None, f"could not resolve {obj} to its uuid: HTTP {response.status_code} {problem(response)}"
    properties = _as_record(_as_record(response.json()).get("properties"))
    uuid = properties.get("rask.uuid")
    if not isinstance(uuid, str) or not uuid:
        return None, f"{obj} answers no rask.uuid, so no grant can name it"
    return {**step.body, "object": f"{kind}:{uuid}"}, ""


def _read(http: httpx.Client, path: str) -> tuple[object | None, str]:
    """GET `path` as JSON, or `None` and why it could not be read.

    It does not raise, so the summary is still printed after the writes.
    """
    try:
        response = http.get(path)
    except httpx.HTTPError as exc:
        return None, f"GET {path} -> {type(exc).__name__}: {exc}"
    if not response.is_success:
        return None, f"GET {path} -> HTTP {response.status_code} {problem(response)}"
    try:
        return response.json(), ""
    except ValueError:
        return None, f"GET {path} -> HTTP {response.status_code} with a body that is not JSON: {(response.text or '')[:200]!r}"


def _read_every_page(http: httpx.Client, path: str, *, key: str) -> tuple[list[object] | None, str]:
    """Every item under `key` across a listing's pages, or `None` and why a page could not be read."""
    items: list[object] = []
    token: str | None = None
    while True:
        payload, note = _read(http, path if token is None else f"{path}?page_token={quote(token, safe='')}")
        page = _as_record(payload)
        if not isinstance(page.get(key), list):
            return None, note or f"GET {path} answered {type(payload).__name__}, not a page of {key}"
        items.extend(_as_list(page.get(key)))
        following = page.get("page_token")
        if not isinstance(following, str) or not following:
            return items, ""
        token = following


def _as_list(value: object) -> list[object]:
    """`value`, or an empty list when it is no list. The summary then reports what it held as missing."""
    return list(value) if isinstance(value, list) else []


def _as_record(value: object) -> dict[str, object]:
    """`value`, or an empty dict when it is no JSON object."""
    return {str(key): item for key, item in value.items()} if isinstance(value, dict) else {}


def summarize(http: httpx.Client, estate: Estate) -> list[str]:
    """Print the estate as the catalog lists it. Returns a line for each planned object it does not list."""
    print("\n== the estate now (read back from the catalog)")
    problems: list[str] = []

    def absent(note: str) -> None:
        print(f"  !! {note}", file=sys.stderr)
        problems.append(note)

    listed_projects, note = _read_every_page(http, "/management/v1/projects", key="projects")
    if listed_projects is None:
        absent(note)
        return problems
    records = [_as_record(item) for item in listed_projects]
    listed = {str(record["project"]): record for record in records if "project" in record}

    for project in estate.projects:
        record = listed.get(project.id)
        if record is None:
            absent(f"project {project.id} is absent from GET /management/v1/projects — the registry never got it")
        else:
            _summarize_listed_project(project, record, absent=absent)
        if project.roles:
            _summarize_roles(http, project, absent=absent)
        # Checked for a missing project too, so that its namespaces are reported.
        for warehouse_spec in project.warehouses:
            for namespace in warehouse_spec.namespaces:
                _summarize_namespace(http, warehouse_spec, namespace, absent=absent)
    return problems


def _summarize_listed_project(project: Project, record: dict[str, object], *, absent: Callable[[str], None]) -> None:
    print(f"  project {project.id}")
    held: set[str] = set()
    for entry in (_as_record(item) for item in _as_list(record.get("warehouses"))):
        held.add(str(entry.get("id")))
        print(f"    warehouse {entry.get('id')}  bucket={entry.get('bucket')}  status={entry.get('status')}")
    admins = ", ".join(str(admin) for admin in _as_list(record.get("admins")))
    print(f"    admins: {admins or '(none — FGA off or unavailable)'}")
    for warehouse_spec in project.warehouses:
        if warehouse_spec.id not in held:
            absent(f"warehouse {warehouse_spec.id} is absent from project {project.id}'s warehouses")


def _summarize_roles(http: httpx.Client, project: Project, *, absent: Callable[[str], None]) -> None:
    path = f"/management/v1/projects/{project.id}/roles"
    try:
        if http.get(path).status_code in FGA_OFF:
            print("    roles: (none — authorization is off)")
            return
    except httpx.HTTPError:
        pass  # the read below reports it
    payload, note = _read(http, path)
    if not isinstance(payload, dict):
        absent(note or f"project {project.id}'s roles could not be listed")
        return
    names = [str(_as_record(item).get("name")) for item in _as_list(_as_record(payload).get("roles"))]
    print(f"    roles: {', '.join(names) or '(none)'}")
    for role in project.roles:
        if role.name not in names:
            absent(f"role {role.name} is absent from project {project.id}'s roles")


def _summarize_namespace(http: httpx.Client, warehouse: Warehouse, namespace: Namespace, *, absent: Callable[[str], None]) -> None:
    ident = namespace_id(warehouse, namespace)
    listed, note = _read_every_page(http, f"/v1/namespace/{ident}/table/list", key="tables")
    if listed is None:
        absent(note)
        return
    tables = [str(name) for name in listed]
    print(f"    namespace {ident}: {', '.join(tables) or '(no tables)'}")
    for table in namespace.tables:
        if table not in tables and f"{ident}{CATALOG_DELIMITER}{table}" not in tables:
            absent(f"table {table} is absent from namespace {ident}")


def main(argv: Sequence[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    """Seed the estate. Returns 0 when no step failed and every object was read back."""
    parser = argparse.ArgumentParser(description="Seed the demo estate through the catalog's real APIs, in hierarchy order.")
    parser.add_argument("--catalog", default=CATALOG_URL, help=f"catalog base URL (default {CATALOG_URL})")
    parser.add_argument("--token-file", type=Path, help="a file holding the OIDC bearer for the governed doors (none = auth off)")
    parser.add_argument("--timeout", type=float, default=30.0, help="per-request timeout in seconds (default 30)")
    parser.add_argument("--dry-run", action="store_true", help="print the calls in order, make none of them")
    parser.add_argument(
        "--map", action="append", default=[], metavar="NAME=PRINCIPAL", help="override a demo identity's principal, <idp-id>~<user id> (repeatable)"
    )
    args = parser.parse_args(argv)

    principals = _principals(args.map)
    if principals is None:
        return 1

    steps = plan(DEMO_ESTATE, principals)
    print(f"  {len(steps)} steps against {args.catalog}")
    print(f"  identities mapped to their principal: {', '.join(sorted(principals))}")
    token = args.token_file.read_text(encoding="utf-8").strip() if args.token_file is not None else ""
    print(f"  bearer: {'yes' if token else 'NO — assuming an auth-off stack'}")
    if args.dry_run:
        for step in steps:
            print(f"    {step.layer:9} {step.method:4} {step.path}  {json.dumps(step.body) if step.body else ''}")
        return 0

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(base_url=args.catalog.rstrip("/"), timeout=args.timeout, headers=headers, transport=transport) as http:
        outcomes = seed(http, steps)
        problems = summarize(http, DEMO_ESTATE)

    return _report(outcomes, problems)


def _principals(overrides: Sequence[str]) -> dict[str, str] | None:
    """`DEX_PRINCIPALS` with each `NAME=PRINCIPAL` applied, or `None` when one is malformed."""
    principals = dict(DEX_PRINCIPALS)
    for pair in overrides:
        name, _, principal = pair.partition("=")
        if not principal:
            print(f"!! --map wants NAME=PRINCIPAL, got {pair!r}", file=sys.stderr)
            return None
        principals[name] = principal
    return principals


def _report(outcomes: list[Outcome], problems: list[str]) -> int:
    """Print the tally and every failure, and return the exit code."""
    tally: dict[str, int] = {}
    for outcome in outcomes:
        tally[outcome.state] = tally.get(outcome.state, 0) + 1
    print("\n  " + "  ".join(f"{state}={count}" for state, count in sorted(tally.items())))
    failed = [outcome for outcome in outcomes if outcome.state == "failed"]
    if failed or problems:
        print("\n!! NOT seeded — the estate is incomplete:", file=sys.stderr)
        for outcome in failed:
            print(f"   {outcome.step.label}: {outcome.note}", file=sys.stderr)
        for note in problems:
            print(f"   read-back: {note}", file=sys.stderr)
        return 1
    print("\n  seeded — every object above exists in the catalog, not only in the tuple store")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
