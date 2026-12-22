"""Load-test tenants declared to the rask operator, and how long it takes to converge them and to release them.

The operator admits only `load-*` ids in `NAMESPACE` (`deploy/operator/values-local.yaml`). The resources carry the
deletion policy Retain, since the catalog refuses the operator's delete of a warehouse that still holds tables. Once
released, a tenant is deleted at the catalog's doors (`tenants.end`).
"""

import json
import os
import time
from collections.abc import Sequence

from chaos import kubectl
from pydantic import BaseModel


NAMESPACE = os.environ.get("RASK_LOAD_OPERATOR_NAMESPACE", "rask-load")
#: Both kinds a tenant is declared as, in the form `kubectl get` takes.
KINDS = "lakehouseprojects.rask.dev,lakehousewarehouses.rask.dev"
POLL_SECONDS = 2.0


class Timed(BaseModel):
    """How long the operator took, and the resources it had not finished when the wait ended."""

    seconds: float
    unfinished: list[str]


def _tenant(project: str, admin: str) -> list[dict[str, object]]:
    meta = {"name": project, "namespace": NAMESPACE}
    return [
        {
            "apiVersion": "rask.dev/v1alpha1",
            "kind": "LakehouseProject",
            "metadata": meta,
            "spec": {"id": project, "admins": [admin], "deletionPolicy": "Retain"},
        },
        {
            "apiVersion": "rask.dev/v1alpha1",
            "kind": "LakehouseWarehouse",
            "metadata": meta,
            "spec": {"projectRef": {"name": project}, "id": project, "bucket": project, "active": True, "deletionPolicy": "Retain"},
        },
    ]


def declare(projects: Sequence[str], *, admin: str) -> None:
    """Declare a project and its warehouse for each of `projects` in one apply, administered by `admin`."""
    items = [item for project in projects for item in _tenant(project, admin)]
    kubectl("--namespace", NAMESPACE, "apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))


def _declared() -> list[dict[str, object]]:
    return json.loads(kubectl("--namespace", NAMESPACE, "get", KINDS, "-o", "json"))["items"]


def _ready(resource: dict[str, object]) -> bool:
    """Whether the operator reports `resource` Ready for the spec it now holds."""
    metadata = resource["metadata"]
    status = resource.get("status") or {}
    assert isinstance(metadata, dict) and isinstance(status, dict)
    return any(c["type"] == "Ready" and c["status"] == "True" and c.get("observedGeneration") == metadata["generation"] for c in status.get("conditions") or [])


def _named(resource: dict[str, object]) -> str:
    metadata = resource["metadata"]
    assert isinstance(metadata, dict)
    return f"{resource['kind']}/{metadata['name']}"


def until_ready(count: int, *, within: float) -> Timed:
    """Wait until `count` resources in `NAMESPACE` are Ready, at most `within` seconds from now."""
    began = time.monotonic()
    while True:
        declared = _declared()
        unready = [_named(r) for r in declared if not _ready(r)]
        if len(declared) == count and not unready:
            return Timed(seconds=time.monotonic() - began, unfinished=[])
        if time.monotonic() - began > within:
            return Timed(seconds=time.monotonic() - began, unfinished=unready or [f"{count - len(declared)} never declared"])
        time.sleep(POLL_SECONDS)


def release(*, within: float) -> Timed:
    """Delete every tenant resource in `NAMESPACE` and wait at most `within` seconds until all are gone."""
    began = time.monotonic()
    kubectl("--namespace", NAMESPACE, "delete", KINDS, "--all", "--wait=false")
    while True:
        left = [_named(r) for r in _declared()]
        if not left or time.monotonic() - began > within:
            return Timed(seconds=time.monotonic() - began, unfinished=left)
        time.sleep(POLL_SECONDS)
