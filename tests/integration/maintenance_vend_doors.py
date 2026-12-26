"""The catalog doors maintenance calls, answered over `respx` for a test of maintenance.

Every vended credential is moto's own key pair, and moto enforces no session policy, so nothing here shows what a vend
allows. A route may go uncalled, and every other request goes where it was sent.
"""

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import Context
from typing import LiteralString
from urllib.parse import quote, unquote

import httpx
import httpx2
import psycopg
import respx
from fastapi.testclient import TestClient

from lakehouse.database import SCHEMA
from lakehouse.events.cloud_events import TRACE_ATTRIBUTES
from lakehouse.records.trash import TrashKind
from tests.vend_answers import vended


#: Where maintenance is told the catalog's door is (`MAINTENANCE_CATALOG_URL`).
CATALOG_URL = "http://catalog.test"
#: moto's key pair, and the store address a client outside the cluster uses, which maintenance must replace with its own.
VENDED = {"aws_access_key_id": "test", "aws_secret_access_key": "test", "aws_endpoint": "http://store.vended.example"}
#: The maintain-tier door's path, the table's id named: `/management/v1/table/{id}/credentials?tier=maintain`.
MAINTAIN_TIER_DOOR = rf"^{CATALOG_URL}/management/v1/table/(?P<table>[^/]+)/credentials"
#: The maintainer door's path, the table's id named: `/management/v1/table/{id}/maintenance/disarm`.
MAINTAINER_DOOR = rf"^{CATALOG_URL}/management/v1/table/(?P<table>[^/]+)/maintenance/disarm"


def described_by(catalog: httpx.Client | httpx2.Client) -> Callable[[str], str]:
    """A callable that asks `catalog` for a table's location by the table's id."""

    def _location(table: str) -> str:
        described = catalog.post(f"/v1/table/{quote(table, safe='$')}/describe", json={})
        assert described.status_code == 200, described.text
        return str(described.json()["location"])

    return _location


def _forwarded_to(catalog: TestClient) -> Callable[..., httpx.Response]:
    """A route's side effect that asks the real app `catalog` as another process would, so only the request's headers carry its trace."""

    def _forward(request: httpx.Request, **_named: str) -> httpx.Response:
        headers = {"Content-Type": "application/json", **{name: request.headers[name] for name in TRACE_ATTRIBUTES if name in request.headers}}
        # `TestClient` runs the app in its caller's context variables, the current trace among them.
        answered = Context().run(catalog.request, request.method, request.url.raw_path.decode("ascii"), content=request.content, headers=headers)
        return httpx.Response(
            answered.status_code, headers={"Content-Type": answered.headers.get("content-type", "application/json")}, content=answered.content
        )

    return _forward


@contextmanager
def maintain_tier_door(location_of: Callable[[str], str], *, catalog: TestClient | None = None) -> Generator[respx.MockRouter]:
    """Answer each maintain-tier vend at `CATALOG_URL`, for the location `location_of` gives the table.

    With `catalog`, the maintainer door (the route named `maintainer`) is forwarded to that real app, which commits.
    """

    def _vend(_request: httpx.Request, table: str) -> httpx.Response:
        location = location_of(unquote(table))
        return httpx.Response(200, json=vended(VENDED, location=location))

    with respx.mock(assert_all_called=False) as router:
        router.post(url__regex=MAINTAIN_TIER_DOOR, params={"tier": "maintain"}, name="vend").mock(side_effect=_vend)
        if catalog is not None:
            router.post(url__regex=MAINTAINER_DOOR, name="maintainer").mock(side_effect=_forwarded_to(catalog))
        router.route().pass_through()
        yield router


#: A trash door's path, its record's kind and uuid named: `/management/v1/trash/{kind}/{uuid}[/<act>]`.
_TRASH_DOOR = rf"^{CATALOG_URL}/management/v1/trash/(?P<kind>table|namespace)/(?P<uuid>[^/?]+)"
#: The reclaim session's answer, moto's key pair.
_RECLAIM_SESSION = vended(VENDED)


def _kind(value: str) -> TrashKind:
    return "namespace" if value == "namespace" else "table"


def _no_record(kind: TrashKind, uuid: str) -> httpx.Response:
    """The catalog's answer for a uuid no trashed object holds."""
    return httpx.Response(404, json={"code": 1 if kind == "namespace" else 4, "detail": f"no trashed {kind} holds the uuid {uuid}"})


def _changed(database_url: str, change: LiteralString, *, kind: str, uuid: str, **values: str) -> tuple[object, ...] | None:
    """Run the statement `change` on one trashed object's row and return the row, or None when the trash holds none."""
    statement = f"{change} WHERE object_uuid = %(uuid)s AND kind = %(kind)s AND dropped_at IS NOT NULL RETURNING refusals"  # noqa: S608 — every caller's own text
    with psycopg.connect(database_url, autocommit=True) as connection:
        return connection.execute(statement, {"uuid": uuid, "kind": _kind(kind), **values}).fetchone()


def end_door(database_url: str) -> Callable[[httpx.Request, str, str], httpx.Response]:
    """The end door `trash_doors` answers with. It deletes the object's row without judging, as the catalog does, whether
    the object's place is empty."""

    def _end(_request: httpx.Request, kind: str, uuid: str) -> httpx.Response:
        if _changed(database_url, f"DELETE FROM {SCHEMA}.governed_objects", kind=kind, uuid=uuid) is None:
            return _no_record(_kind(kind), uuid)
        return httpx.Response(200, json={"tuples_revoked": 0})

    return _end


@contextmanager
def trash_doors(database_url: str) -> Generator[respx.MockRouter]:
    """Answer each trash door with no catalog running, acting on the rows of the catalog's database at `database_url`.

    A release stamps the object's row and revokes no grant, an end deletes the row, and a refusal is counted on it. An
    unknown uuid is a 404. Nothing judges whether the catalog would have refused. The routes are named `credentials`,
    `release`, `end` and `refusals`, so a test can answer one otherwise.
    """
    objects = f"UPDATE {SCHEMA}.governed_objects"

    def _release(_request: httpx.Request, kind: str, uuid: str) -> httpx.Response:
        if _changed(database_url, f"{objects} SET released_at = coalesce(released_at, clock_timestamp())", kind=kind, uuid=uuid) is None:
            return _no_record(_kind(kind), uuid)
        return httpx.Response(200, json={"tuples_revoked": 0, "stamped": True})

    def _note(request: httpx.Request, kind: str, uuid: str) -> httpx.Response:
        reason = str(json.loads(request.content)["reason"])
        noted = _changed(
            database_url, f"{objects} SET refusals = refusals + 1, refused_at = clock_timestamp(), refusal = %(reason)s", kind=kind, uuid=uuid, reason=reason
        )
        return _no_record(_kind(kind), uuid) if noted is None else httpx.Response(200, json={"attempts": noted[0]})

    with respx.mock(assert_all_called=False) as router:
        router.post(url__regex=rf"{_TRASH_DOOR}/credentials$", name="credentials").mock(return_value=httpx.Response(200, json=_RECLAIM_SESSION))
        router.post(url__regex=rf"{_TRASH_DOOR}/release$", name="release").mock(side_effect=_release)
        router.delete(url__regex=rf"{_TRASH_DOOR}$", name="end").mock(side_effect=end_door(database_url))
        router.post(url__regex=rf"{_TRASH_DOOR}/refusals$", name="refusals").mock(side_effect=_note)
        router.route().pass_through()
        yield router


@contextmanager
def catalog_doors(catalog: TestClient) -> Generator[respx.MockRouter]:
    """Forward each trash, grant, clone-ending and idempotency-record door to the real app `catalog`.

    The reclaim session's credential is the exception: moto's key pair, because the app vends none here.
    """

    _forward = _forwarded_to(catalog)

    with respx.mock(assert_all_called=False) as router:
        router.post(url__regex=rf"{_TRASH_DOOR}/credentials$", name="credentials").mock(return_value=httpx.Response(200, json=_RECLAIM_SESSION))
        router.route(url__regex=_TRASH_DOOR, name="trash").mock(side_effect=_forward)
        router.route(url__regex=rf"^{CATALOG_URL}/management/v1/grants/", name="grants").mock(side_effect=_forward)
        router.route(url__regex=rf"^{CATALOG_URL}/management/v1/clone-endings", name="clone-endings").mock(side_effect=_forward)
        router.route().pass_through()
        yield router
