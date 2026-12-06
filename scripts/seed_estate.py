#!/usr/bin/env python3
"""Seed the demo estate through the catalog's REAL APIs, in hierarchy order.

WHY IT GOES THROUGH THE DOORS — the ghost projects. A tuple write does not require its object to exist: OpenFGA
stores ``user:alice admin project:acme`` whether or not any catalog registry record calls ``acme`` a tenant, so a
seed that writes tuples straight to the store leaves projects the catalog has never heard of — authorization says
they are there, the registry says nothing, and the projects gallery breaks on the difference (measured on the live
estate: three such projects). A seed that writes authz without writing
EXISTENCE can manufacture a state no user could ever reach through the UI, and then every surface built
on the catalog reads that state as corruption.

So this seeds the same estate through the doors a human uses, in the order the hierarchy demands:

    POST /management/v1/projects                        the estate admin mints the tenant
    POST /management/v1/warehouses                      a project admin gives it a bucket
    POST /v1/namespace/{warehouse}${ns}/create          the namespaces inside that warehouse
    POST /v1/table/{warehouse}${ns}${name}/declare      the tables inside those namespaces
    POST /management/v1/projects/{id}/roles             each project's roles
    PUT  /management/v1/projects/{id}/roles/{role}/assignees   who is in each role
    POST /management/v1/access/tuples                   the extra grants, LAST

Every guard therefore runs: an unknown tenant 404s at the warehouse door naming ``POST /management/v1/projects``,
a namespace's name begins with the warehouse it lives in, and a table cannot be declared outside a namespace.
**A state that cannot be reached through the UI cannot be seeded here either** — which is the whole point, and the
reason the grants go last: a grant whose object is a create that FAILED is skipped rather than written, because
writing it is precisely how a ghost is made.

THE ESTATE MIRRORS THE FGA FIXTURES (``lakehouse/governed/auth/model.fga.yaml``), the same set
``fga model test`` asserts against, so this is the tested estate rather than a toy: three
projects, three warehouses, the three namespaces under acme (``raw``, ``cleaned`` and ``served``), each project's admins as a role of
that project, a stewards persona,
and the users that exercise the interesting cases (a writer who is NO classifier, a classifier who
reaches served only through a role, a tenant member who is not an admin). Three deliberate differences:

* **A warehouse is named for its tenant and holds its bucket.** The fixtures write ``warehouse:acme_bucket``;
  here the warehouse is ``acme`` over the bucket ``acme-bucket``, because a warehouse's id is the first segment
  of every name inside it, and ids are DNS-safe (``^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$``), so an underscore
  cannot be created through the API at all.
* **A namespace is named inside its warehouse, in words that carry no layering.** The fixtures' ``namespace:acme_gold``
  is ``acme$served`` here: the namespace ``served`` of the warehouse ``acme`` (``acme_silver`` is ``acme$cleaned``,
  ``acme_bronze`` is ``acme$raw``).
* **A table or namespace is named by its PATH and granted on its uuid.** The fixtures name
  ``table:acme_silver_features`` as a flat illustrative id; a table created through the real door is named
  ``<warehouse>$<namespace>$<name>``, and OpenFGA holds its grants on the uuid the catalog minted for it
  (``table:<uuid>``, ADR 0173 §8). This file names objects by path, so git never holds a minted uuid, and each grant resolves its
  object through DescribeTable or DescribeNamespace when it is sent.
* **A role is named ``role:<project>/<name>``** and held by the uuid its project's role door mints ([[LH-557]]):
  the fixtures' ``role:acme_admins`` is ``role:acme/admins`` here, and each call naming a role resolves it through
  ``GET /management/v1/projects/{id}/roles`` when it is sent.

One fixture tuple is deliberately NOT seeded, for the ghost reason this script exists for:
``user:root_admin owner warehouse:lance_catalog`` (the estate root is the bootstrap job's to grant, not a
demo seed's).

THE SUBJECT MAPPING: the fixtures say ``user:alice``, and a grant names a principal,
``<idp-id>~<user id>`` ([[LH-063]]), so the catalog refuses the literal. The development Dex's identities are rewritten
to their principals; every other name is a persona with no IdP account, named under the ``demo`` idp id no connector
maps, so it still makes the graph worth reading and still names an identity provider.

Idempotent by construction: project, warehouse and tuple creates are idempotent server-side, and the two
that are not (namespace, table) treat an already-exists 409 as convergence and SAY so. Re-running over a
partial seed is the normal case.

Usage (against a reachable catalog — ``kubectl port-forward svc/rask-catalog 2333:2333``)::

    uv run python scripts/seed_estate.py
    uv run python scripts/seed_estate.py --dry-run
    uv run python scripts/seed_estate.py --token-file <a file holding the Dex id_token, readable by you alone>
    uv run python scripts/seed_estate.py --map alice=<sub> --map bob=<sub>

The bearer is read from a file, never from the environment or an argument: either is readable by every process of the
same user. With no ``--token-file`` the seed sends no bearer, for an auth-off local stack.

Env (argparse overrides it)::

    SEED_CATALOG_URL    default http://127.0.0.1:2333

Exits non-zero if any step failed OR the read-back does not SHOW every object the plan named — a seed that
cannot show you what it made has not proved anything, and "the calls returned 2xx" is not the claim being
made here. The registry is the witness, so the summary compares against it rather than reprinting the plan.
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


#: The catalog's own port (``rask-catalog``), not the edge's — the seed drives the service directly so
#: a routing problem in front of it cannot be mistaken for a guard's refusal.
CATALOG_URL = os.environ.get("SEED_CATALOG_URL", "http://127.0.0.1:2333")

#: The development Dex's two static demo identities as the principals they are: `dex~` and the userID the Dex fixture
#: declares (deploy/fixtures/dex/chart/values.yaml, `scripts/dex_principal.py`): a seed that drifted from them would
#: grant a principal nobody can sign in as.
DEX_PRINCIPALS: Final = frozendict(
    {
        "alice": "dex~08a8684b-db88-4b73-90a9-3cd1661f5466",
        "bob": "dex~1b6e2f5a-7c4d-4e9b-9f1a-2d3c4b5a6e7f",
    }
)

#: The idp id a demo persona is a principal of. No connector maps it, so no token signs in as a persona: it exists only
#: in the graph it makes worth reading, and still names an identity provider, as every grant must ([[LH-063]]).
DEMO_IDP = "demo"

#: A status a step tolerates → (outcome state, the word printed for it).
#:
#: ONLY the creates the server does not already make idempotent carry this. A 409 from
#: ``POST /management/v1/warehouses`` is a cross-tenant id/bucket collision — the guard's whole purpose — and
#: swallowing it as "already there" would hide exactly the takeover it just refused.
CONVERGED: Final = frozendict({409: ("converged", "already exists")})
#: An FGA-backed door (``/management/v1/access``, a project's roles) answers 406 ``Unsupported`` when the stack runs
#: auth-off (``lakehouse.problems.ns_errors``): there is no tuple store to seed, which is a legitimate local configuration, not a
#: failure. Loud, never silent — the estate is then unguarded. What hangs off a skipped step is skipped with it.
FGA_OFF: Final = frozendict({406: ("skipped", "authorization is off — no tuple store to seed")})
#: A role's create: converged when the project already holds the name, skipped when authorization is off.
ROLE_CREATE: Final = CONVERGED | FGA_OFF


# --------------------------------------------------------------------------- #
# The estate description — declarative; the walk below is what turns it into calls
# --------------------------------------------------------------------------- #


class Namespace(BaseModel):
    """One namespace of a warehouse, by its name inside the warehouse, and the tables declared inside it."""

    model_config = ConfigDict(frozen=True)

    name: str
    tables: tuple[str, ...] = ()


class Warehouse(BaseModel):
    """One warehouse = one S3 bucket, and the first segment of every name inside it. ``bucket`` defaults to the id
    server-side."""

    model_config = ConfigDict(frozen=True)

    id: str
    namespaces: tuple[Namespace, ...] = ()
    bucket: str | None = None


class Role(BaseModel):
    """One role of a project ([[LH-557]]), and the subjects assigned it (``user:<name>`` or ``role:<project>/<name>``)."""

    model_config = ConfigDict(frozen=True)

    name: str
    assignees: tuple[str, ...] = ()


class Project(BaseModel):
    """A tenant — the TOP of the hierarchy. One project may hold many warehouses, and its roles."""

    model_config = ConfigDict(frozen=True)

    id: str
    warehouses: tuple[Warehouse, ...] = ()
    roles: tuple[Role, ...] = ()


class Grant(BaseModel):
    """One raw tuple written through ``POST /management/v1/access/tuples`` after the objects exist.

    A grant on a TABLE names it by its id, its PATH (``<warehouse>$<namespace>$<name>``), and is written on the uuid DescribeTable
    answers for that id (ADR 0173 §8), after the declare that makes it: a tuple written against an object that does not
    exist is the ghost this whole script is built to stop making.
    """

    model_config = ConfigDict(frozen=True)

    user: str
    relation: str
    object: str


class Estate(BaseModel):
    """Everything to seed: the hierarchy, then the grants that decorate it."""

    model_config = ConfigDict(frozen=True)

    projects: tuple[Project, ...]
    grants: tuple[Grant, ...] = ()


DEMO_ESTATE = Estate(
    projects=(
        Project(
            id="acme",
            # alice is in no role: the seed runs as her, and no door lets a caller assign herself to a role (a grant may not
            # raise its caller's own access); she administers every project she creates through its creator's admin.
            roles=(Role(name="admins", assignees=("user:bob",)), Role(name="stewards", assignees=("user:carol",))),
            warehouses=(
                Warehouse(
                    id="acme",
                    bucket="acme-bucket",
                    namespaces=(
                        # The namespaces the fixtures describe. raw holds no table there, and
                        # holding none here too keeps the two readable as the same estate.
                        Namespace(name="raw"),
                        # The table layer POSTs `/declare` with `parent=namespace:<ns>`, which is the link
                        # a warehouse rung needs to reach the table.
                        Namespace(name="cleaned", tables=("features",)),
                        Namespace(name="served", tables=("catalog",)),
                    ),
                ),
            ),
        ),
        # bob administers research too, through research's own role: a role is one project's. Its warehouse carries no
        # namespaces, exactly as the fixtures leave it.
        Project(id="research", roles=(Role(name="admins", assignees=("user:bob",)),), warehouses=(Warehouse(id="research", bucket="research-bucket"),)),
        Project(
            id="beta",
            roles=(Role(name="admins", assignees=("user:frank",)),),
            warehouses=(
                Warehouse(
                    id="beta",
                    bucket="beta-bucket",
                    # The MANAGED-ACCESS scope (C4). The fixtures put it on its OWN warehouse on purpose:
                    # the flag changes who may grant, so setting it on acme would silently rewrite
                    # every grant-axis expectation over there.
                    namespaces=(Namespace(name="locked", tables=("records",)),),
                ),
            ),
        ),
    ),
    grants=(
        # Each project's admins role administers it, which is what makes alice and bob admins of acme AND research.
        Grant(user="role:acme/admins#assignee", relation="admin", object="project:acme"),
        Grant(user="role:research/admins#assignee", relation="admin", object="project:research"),
        Grant(user="role:beta/admins#assignee", relation="admin", object="project:beta"),
        # dave: a plain WRITER on the bucket — writes any namespace, and holds no other rung.
        Grant(user="user:dave", relation="writer", object="warehouse:acme"),
        # NO READ GRANT FOR A CLIENT'S OWN SERVICE ACCOUNT, and its absence is the control (Q17-8 / §F2-2 F2-4).
        # A client that sends its own identity when there is no session makes it the ANONYMOUS principal —
        # granting it reader on a tenant's namespaces is granting the public those namespaces. A human reads a tenant's
        # lineage with their OWN bearer; if a surface needs to be public, grant this subject that surface
        # explicitly and it becomes visible in the model.
        # carol: reaches served ONLY through a role, plus reader on the bucket so she can read cleaned.
        Grant(user="role:acme/stewards#assignee", relation="classifier", object="namespace:acme$served"),
        Grant(user="user:carol", relation="reader", object="warehouse:acme"),
        # gina: a plain tenant member (not via acme's admins role): listed in the tenant and granted no data rung.
        Grant(user="user:gina", relation="member", object="project:acme"),
        # ---- UPWARD VISIBILITY (C1) --------------------------------------------------------------
        # ivan holds ONE grant, on ONE table. The containers above it become VISIBLE — the breadcrumb
        # to his own data resolves instead of 403ing — while a SIBLING namespace stays invisible. This is
        # the only persona whose object is a table.
        Grant(user="user:ivan", relation="reader", object="table:acme$served$catalog"),
        # ---- THE GRANT AXIS (C2) — administering access is not the same as holding it -------------
        # judy: grant authority on the bucket and NO data rung — the access-review persona that was
        # unexpressible while granting was welded to `owner`.
        Grant(user="user:judy", relation="manage_grants", object="warehouse:acme"),
        # kevin: a DELEGATE on the cleaned namespace — a writer who may hand on exactly what he holds, and
        # no more.
        Grant(user="user:kevin", relation="writer", object="namespace:acme$cleaned"),
        Grant(user="user:kevin", relation="pass_grants", object="namespace:acme$cleaned"),
        # leo: holds the grant OPTION and no rung — the option is worthless alone, by construction.
        Grant(user="user:leo", relation="pass_grants", object="namespace:acme$cleaned"),
        # ---- MANAGED ACCESS (C4) -----------------------------------------------------------------
        # The flag, written as the ONE canonical tuple the catalog stores it as (`_MANAGED_ACCESS_SUBJECT`
        # in the catalog's access endpoints). `user:*` is a TYPE RESTRICTION used as a switch, not a
        # public grant: no rule reads it as "everyone", only `managed_access_inheritance` reads it at
        # all. It has a real door of its own (`POST /management/v1/warehouses/{id}/managed-access/set`), but that
        # door is gated on `can_set_managed_access` HELD ON THE WAREHOUSE, which is a tenant's relation and
        # not a seed's; the raw tuple editor is where every other grant here goes and it accepts the
        # flag as the directly-assignable relation it is.
        Grant(user="user:*", relation="managed_access", object="warehouse:beta"),
        # mona OWNS the namespace inside the managed scope — which would normally carry the right to grant,
        # and under the flag does not. She keeps every data power.
        Grant(user="user:mona", relation="owner", object="namespace:beta$locked"),
        # nora is the records manager: grant authority at the warehouse, which the flag centralizes on her.
        Grant(user="user:nora", relation="manage_grants", object="warehouse:beta"),
    ),
)


# --------------------------------------------------------------------------- #
# The walk
# --------------------------------------------------------------------------- #


class Step(BaseModel):
    """One HTTP call, plus what it means for the ones that come after it.

    ``key`` is the object this step brings into existence (also its FGA object id), ``parents`` the objects
    that must exist first. A step whose parent failed is SKIPPED, not attempted — for a create that keeps
    the output honest, and for a grant it is load-bearing: a tuple write succeeds against an object that
    does not exist, which is the ghost this script exists to stop making.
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
    """The principal a demo grant's ``user:<name>`` names: an IdP identity's own, else a persona's under ``demo``.

    Only the subject side is rewritten, and never the wildcard ``user:*``. A ``user:`` id never appears as an OBJECT in
    this model, and rewriting a userset or an object would invent a resource rather than name a principal.
    """
    if not subject.startswith("user:") or subject == "user:*":
        return subject
    name = subject.removeprefix("user:")
    return principals.get(name, f"{DEMO_IDP}~{name}")


#: A role named by its project and name, ``role:<project>/<name>``, as git names it; never a uuid.
_ROLE_REF = re.compile(r"role:([a-z0-9][a-z0-9-]*)/([^#/{}]+)")


def role_ref(project: str, name: str) -> str:
    """How the seed names a role of ``project``: ``role:<project>/<name>``."""
    return f"role:{project}/{name}"


def _warehouse_pairs(estate: Estate) -> list[tuple[Project, Warehouse]]:
    """Every ``(project, warehouse)`` in the estate — the warehouse layer, flattened."""
    return [(project, warehouse) for project in estate.projects for warehouse in project.warehouses]


def _namespace_pairs(estate: Estate) -> list[tuple[Warehouse, Namespace]]:
    """Every ``(warehouse, namespace)`` in the estate — the namespace layer, flattened."""
    return [(warehouse, namespace) for _, warehouse in _warehouse_pairs(estate) for namespace in warehouse.namespaces]


def _table_pairs(estate: Estate) -> list[tuple[Warehouse, Namespace, str]]:
    """Every ``(warehouse, namespace, table name)`` in the estate — the table layer, flattened."""
    return [(warehouse, namespace, table) for warehouse, namespace in _namespace_pairs(estate) for table in namespace.tables]


def namespace_id(warehouse: Warehouse, namespace: Namespace) -> str:
    """The namespace's id, ``<warehouse>$<namespace>``: the first segment of every name is its warehouse."""
    return f"{warehouse.id}{CATALOG_DELIMITER}{namespace.name}"


def _warehouse_body(project: Project, warehouse: Warehouse) -> dict[str, object]:
    """The create payload. ``bucket`` is OMITTED when unset rather than sent as null: absent is the wire contract for
    "defaults to the id"."""
    body: dict[str, object] = {"id": warehouse.id, "project": project.id}
    if warehouse.bucket:
        body["bucket"] = warehouse.bucket
    return body


def plan(estate: Estate, principals: Mapping[str, str]) -> list[Step]:
    """The estate description flattened into calls, LAYER BY LAYER: projects, warehouses, namespaces,
    tables, then grants.

    Layer-by-layer rather than depth-first per tenant on purpose: it makes the invariant the script is
    built on ("no warehouse is attempted until every project exists") true of the whole run, not just of
    one branch — so a single broken tenant cannot leave a later one half-made.
    """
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
            # The spec's own door: the id's first segment names the warehouse, so the namespace lands in its root.
            # The spec's default mode, Create, answers 409 for a namespace already there, which is convergence.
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
            # `declare` and not `create`: it reserves an EMPTY table over JSON and seeds the same
            # ownership + lineage a create does, where `create` wants an Arrow stream. A seed's job is
            # that the object exists and is governed, not that it holds rows.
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
            # The role's uuid is minted by its create, so the path names the role and is resolved when it is sent.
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
                # No key: a tuple brings nothing into existence, so nothing hangs off it. Its parents are the
                # object it decorates and the role it names, each WHEN this run is what creates it — see Step.
                parents=tuple(named for named in (grant.object, user.partition("#")[0]) if named in planned),
                tolerate=FGA_OFF,
            )
        )
    return steps


# --------------------------------------------------------------------------- #
# Execution + reporting
# --------------------------------------------------------------------------- #


class Outcome(BaseModel):
    """What one step actually did: ``created`` / ``converged`` / ``skipped`` / ``failed``."""

    model_config = ConfigDict(frozen=True)

    step: Step
    state: str
    note: str = ""


def problem(response: httpx.Response) -> str:
    """The refusal in the guard's OWN words — the RFC 9457 ``title``/``detail``/``code``, not a bare status.

    A seed exists to make a refusal legible: "403" says nothing, "PermissionDeniedError [code 15]:
    can_create_namespace required on warehouse:acme" says what to do next.
    """
    try:
        body = response.json()
    except ValueError:
        return (response.text or "").strip()[:400] or "<empty body>"
    if not isinstance(body, dict):
        return json.dumps(body)[:400]
    title = str(body.get("title") or "")
    detail = str(body.get("detail") or body.get("error") or "")
    if errors := body.get("errors"):
        # The validation failure's shape carries no `detail` — the field errors ARE the message.
        detail = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errors if isinstance(e, dict))
    code = body.get("code")
    head = f"{title} [code {code}]" if code is not None and title else title
    if head and detail:
        return f"{head}: {detail}"
    return detail or head or json.dumps(body)[:400]


def seed(http: httpx.Client, steps: Sequence[Step]) -> list[Outcome]:
    """Walk the plan, printing one line per step; never stop early, never lie about what landed."""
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
    """Send one step, printing its line: what became of it, and whether the steps beneath it are skipped."""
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
    """The uuid of the role ``ref`` (``role:<project>/<name>``) names, read from its project's role door, or a note."""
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
    """``step`` with each role it names by ``role:<project>/<name>`` named by its uuid: ``{ref}`` in the path becomes the
    bare uuid, ``ref`` in a body value ``role:<uuid>``. A role that cannot be resolved is a note."""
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
    """``body`` with each value naming a role by ``role:<project>/<name>`` naming it ``role:<uuid>``, or a note."""
    resolved: dict[str, object] = {}
    for field, value in body.items():
        if isinstance(value, str) and (matched := _ROLE_REF.match(value)) is not None:
            role_id, note = _role_id(http, matched.group(0), role_ids)
            if role_id is None:
                return resolved, f"could not resolve {matched.group(0)}: {note}"
            value = f"role:{role_id}{value[matched.end() :]}"
        resolved[field] = value
    return resolved, ""


#: The object types whose grants OpenFGA holds by the uuid the catalog minted, never by name (ADR 0173 §8, [[LH-524]]).
_UUID_KEYED = ("table", "namespace")


def _governed_body(http: httpx.Client, step: Step) -> tuple[dict[str, object] | None, str]:
    """A grant step's body with a table or namespace named by the uuid the catalog resolves its name to, or a note.

    Git names every object by name, and a uuid is minted when the object is created, so the seed resolves each when
    it grants (DescribeTable / DescribeNamespace answer ``rask.uuid``) and git never holds one. Any other step, and a
    grant on any other object, is sent as planned.
    """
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
    """GET ``path`` and DECODE it, collapsing transport failure, refusal and an unreadable body into one note.

    All three are the same finding for a read-back — "the estate could not be shown" — and all three have
    to be caught HERE: an exception escaping this function aborts the run AFTER the writes landed, which is
    the one moment the operator most needs the summary. A 200 carrying HTML (a proxy answering instead of
    the catalog) is exactly that case, and it is the likeliest one when the URL is wrong.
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
    """Every item a paged listing at ``path`` answers under ``key``, following its ``page_token`` to the end; ``None`` and
    the note of the first page that could not be read."""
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
    """``value`` when it really is a list, else empty.

    The read-back parses whatever the catalog sent, so every field is ``object`` until proven otherwise. A
    field of the wrong shape must degrade to "nothing there" — which the comparison then reports as missing
    — rather than raise, because an exception here loses the summary after the writes have landed.
    """
    return list(value) if isinstance(value, list) else []


def _as_record(value: object) -> dict[str, object]:
    """``value`` when it really is a JSON object, else empty. Same posture as :func:`_as_list`."""
    return {str(key): item for key, item in value.items()} if isinstance(value, dict) else {}


def summarize(http: httpx.Client, estate: Estate) -> list[str]:
    """Print the estate as the CATALOG now sees it, COMPARED against the plan; return everything missing.

    Read back and checked, not merely printed. A 2xx on every write proves the calls were ACCEPTED, and the
    ghost estate is precisely the state where authorization agrees and the registry does not — so a summary
    that only renders whatever the catalog happens to return can print an empty estate under a run that
    reports success. Every project, warehouse, namespace and table the plan named must appear in a real
    read; one that does not is returned as a failure, because the closing claim of this script is that they
    exist in the catalog and not only in the tuple store.
    """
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
        # Read the namespaces WHETHER OR NOT the project listed. Nesting this under the listing is how a
        # missing tenant takes its whole subtree's verification down with it in silence — and a subtree
        # nobody checked is indistinguishable from one that is there.
        for warehouse_spec in project.warehouses:
            for namespace in warehouse_spec.namespaces:
                _summarize_namespace(http, warehouse_spec, namespace, absent=absent)
    return problems


def _summarize_listed_project(project: Project, record: dict[str, object], *, absent: Callable[[str], None]) -> None:
    """Print one listed project's warehouses and admins, reporting every planned warehouse it does not hold."""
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
    """Print one project's roles as its role door lists them, reporting every planned role that is not there."""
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
    """Print one namespace's tables as the catalog lists them, reporting every declared table that is not there."""
    ident = namespace_id(warehouse, namespace)
    payload, note = _read(http, f"/v1/namespace/{ident}/table/list")
    if not isinstance(payload, dict):
        absent(note or f"namespace {ident} could not be listed")
        return
    tables = [str(name) for name in _as_list(_as_record(payload).get("tables"))]
    print(f"    namespace {ident}: {', '.join(tables) or '(no tables)'}")
    for table in namespace.tables:
        # `list_tables` answers with names relative to the namespace; the qualified form is accepted too
        # rather than depending on which one a given catalog build returns.
        if table not in tables and f"{ident}{CATALOG_DELIMITER}{table}" not in tables:
            absent(f"table {table} is absent from namespace {ident}")


def main(argv: Sequence[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    """Seed the estate; return 0 only when every step landed AND the result could be read back."""
    parser = argparse.ArgumentParser(description="Seed the demo estate through the catalog's real APIs, in hierarchy order.")
    parser.add_argument("--catalog", default=CATALOG_URL, help=f"catalog base URL (default {CATALOG_URL})")
    # The catalog accepts ONLY IdP bearers when auth is on, and every door here is a governed write, so a seed against an
    # auth-enabled estate must carry one or the first POST 401s.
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
    """The demo identities' principals with each ``NAME=PRINCIPAL`` override applied, ``None`` for a malformed one."""
    principals = dict(DEX_PRINCIPALS)
    for pair in overrides:
        name, _, principal = pair.partition("=")
        if not principal:
            print(f"!! --map wants NAME=PRINCIPAL, got {pair!r}", file=sys.stderr)
            return None
        principals[name] = principal
    return principals


def _report(outcomes: list[Outcome], problems: list[str]) -> int:
    """Print the tally and what did not land or read back: 0 only when nothing is missing."""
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
