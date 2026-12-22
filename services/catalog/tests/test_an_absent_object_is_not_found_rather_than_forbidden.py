"""A caller who can see above a name is told it is not found, whether it is absent or only hidden from them.

Every door must answer the two alike: 404 for the absent name and 403 for the hidden one would tell the caller which names
exist. A caller who sees nothing above the name gets 403 either way, and one who sees the object itself is told which
permission is missing.
"""

import contextlib
from pathlib import Path
from typing import Any

import lance_namespace
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.app_state import app_of
from tests.governed_catalog import ROWS, governed_catalog_app
from tests.live_server import serve
from tests.postgres_server import PostgresDatabase


#: The Lance Namespace spec's error codes a stock client reads.
NAMESPACE_NOT_FOUND, TABLE_NOT_FOUND, PERMISSION_DENIED = 1, 4, 15


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    """`db1` with `db1$shared`, which bob reads, and `db1$real` and `db1$private`, which bob does not; alice owns them all."""
    alice = governed_catalog.bearer("alice")
    client = governed_catalog.client
    assert governed_catalog.create_in_the_estate("alice", "db1").status_code == 200
    assert client.post("/v1/namespace/lance_catalog$db1$private/create", json={}, headers=alice).status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    for table in ("shared", "real"):
        created = client.post(f"/v1/table/lance_catalog$db1${table}/create", content=rows, headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert created.status_code == 200, created.text
    granted = client.post("/management/v1/table/lance_catalog$db1$shared/access/grant", json={"user": "dex~bob", "relation": "reader"}, headers=alice)
    assert granted.status_code == 200, granted.text
    return governed_catalog


class _Door(BaseModel):
    """A request that names one object beneath `lance_catalog$db1`, which bob sees and holds nothing on."""

    #: The route, `{name}` standing for the object's name.
    path: str
    kind: str = "table"
    #: The relation the door asks on the object.
    relation: str
    #: An Arrow stream when `None`.
    body: dict[str, Any] | None = {}
    #: A name that holds nothing and one bob cannot see.
    missing: str = "ghost"
    hidden: str = "real"
    #: What bob sees and may not use this door on.
    seen: str | None = "lance_catalog$db1$shared"

    def send(self, catalog: Any, caller: str, name: str) -> Any:  # noqa: ANN401 — GovernedCatalog, and the client's response
        headers = catalog.bearer(caller)
        path = self.path.replace("{name}", name)
        if self.body is None:
            return catalog.client.post(path, content=ROWS, headers={**headers, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
        body = {**self.body, "new_namespace_id": name.split("$")} if "new_namespace_id" in self.body else self.body
        return catalog.client.post(path, json=body, headers=headers)


class _InANamespace(_Door):
    """A request refused on the namespace it names."""

    kind: str = "namespace"
    missing: str = "nowhere"
    hidden: str = "private"
    seen: str | None = "lance_catalog$db1"


_GRANT = {"user": "dex~erin", "relation": "reader"}


@pytest.mark.parametrize(
    "door",
    [
        pytest.param(_Door(path="/v1/table/{name}/describe", relation="can_get_metadata", seen=None), id="a-read"),
        pytest.param(
            _Door(path="/v1/table/{name}/describe", relation="can_get_metadata", missing="nowhere$t", hidden="private$t", seen=None),
            id="a-read-under-a-hidden-namespace",
        ),
        pytest.param(_Door(path="/v1/table/{name}/drop", relation="can_drop"), id="a-drop"),
        pytest.param(_Door(path="/v1/table/{name}/insert", relation="can_write_data", body=None), id="a-data-write"),
        pytest.param(_InANamespace(path="/v1/table/{name}$t/create", relation="can_create_table", body=None), id="a-create-in-a-namespace"),
        pytest.param(_InANamespace(path="/v1/namespace/{name}$n/create", relation="can_create_namespace"), id="a-namespace-made-in-a-namespace"),
        pytest.param(_Door(path="/v1/table/{name}/rename", relation="can_drop", body={"new_table_name": "moved"}), id="a-rename-out-of-a-table"),
        pytest.param(
            _InANamespace(
                path="/v1/table/lance_catalog$db1$bobs/rename",
                relation="can_accept_moved_table",
                body={"new_table_name": "moved", "new_namespace_id": []},
                seen=None,
            ),
            id="a-rename-into-a-namespace",
        ),
        pytest.param(_Door(path="/management/v1/table/{name}/undrop", relation="can_drop", hidden="binned"), id="an-undrop"),
        pytest.param(_Door(path="/management/v1/table/{name}/access/grant", relation="can_grant_reader", body=_GRANT), id="a-grant"),
        pytest.param(_Door(path="/management/v1/table/{name}/access/revoke", relation="can_revoke_grant", body=_GRANT), id="a-revoke"),
    ],
)
def test_a_refused_name_is_not_found_alike_absent_or_hidden_to_a_caller_who_sees_above_it(estate: Any, door: _Door) -> None:  # noqa: ANN401 — GovernedCatalog
    """bob owns `db1$bobs`, so a rename of it is refused on the namespace it would enter. `db1$binned` is in the trash. carol
    holds nothing."""
    for table in ("bobs", "binned"):
        estate.create_table("alice", f"lance_catalog$db1${table}")
    estate.store.write((estate.person("bob"), "owner", f"table:{estate.uuid('table', 'lance_catalog$db1$bobs', 'alice')}"))
    estate.ok("/v1/table/lance_catalog$db1$binned/drop", "alice", json={})
    code = TABLE_NOT_FOUND if door.kind == "table" else NAMESPACE_NOT_FOUND

    for name in (f"lance_catalog$db1${door.missing}", f"lance_catalog$db1${door.hidden}"):
        told = door.send(estate, "bob", name)
        assert (told.status_code, told.json()["code"], told.json()["detail"]) == (404, code, f"{door.kind} '{name}' not found")
        refused = door.send(estate, "carol", name)
        # A rename asks the table it moves first.
        asked = "can_move on table:lance_catalog$db1$bobs" if door.relation == "can_accept_moved_table" else f"{door.relation} on {door.kind}:{name}"
        wording = asked.replace(" on ", " required on ")
        assert (refused.status_code, refused.json()["code"], refused.json()["detail"]) == (403, PERMISSION_DENIED, wording)
    if door.seen is not None:
        seen = door.send(estate, "bob", door.seen)
        assert (seen.status_code, seen.json()["detail"]) == (403, f"{door.relation} required on {door.kind}:{door.seen}")


def test_a_stock_clients_drop_if_exists_succeeds_on_a_table_that_is_not_there(  # noqa: PLR0913 — the root conftest's fixtures
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> None:
    with governed_catalog_app(openfga_store, dex_issuer, tmp_path, monkeypatch, database_url=catalog_database.url, LANCE_S3_ENDPOINT=moto_url) as catalog:
        assert catalog.create_in_the_estate("alice", "db1").status_code == 200
        catalog.create_table("alice", "lance_catalog$db1$there")
        bearer = catalog.bearer("alice")["Authorization"]
        app = app_of(catalog.client)
    left = []

    with serve(app) as url:
        client = lance_namespace.connect("rest", {"uri": url, "headers.Authorization": bearer})
        for table in ("there", "ghost"):
            with contextlib.suppress(lance_namespace.TableNotFoundError):
                client.drop_table(lance_namespace.DropTableRequest(id=["lance_catalog", "db1", table]))
                left.append(table)
        with pytest.raises(lance_namespace.TableNotFoundError) as missing:
            client.drop_table(lance_namespace.DropTableRequest(id=["lance_catalog", "db1", "ghost"]))

    # The table that stood was dropped, and the drop of the other raised the one error the client expects.
    assert (left, missing.value.code) == (["there"], TABLE_NOT_FOUND)


@pytest.fixture
def cascaded(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """alice's `tree$kids`, dropped by a cascade on `tree` in the way `request.param` names.

    `recoverable` and `destroyed` drop it with and without a grace period, and `db1$sub` the same way. `recreated` drops it
    recoverably, and bob then creates a `tree` of his own.
    """
    layout = request.param
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "0" if layout == "destroyed" else "7")
    catalog = request.getfixturevalue("estate")
    alice = catalog.bearer("alice")
    assert catalog.create_in_the_estate("alice", "tree").status_code == 200
    for namespace in ("lance_catalog$tree$kids", "lance_catalog$db1$sub", "lance_catalog$db1$sub$leaf"):
        assert catalog.client.post(f"/v1/namespace/{namespace}/create", json={}, headers=alice).status_code == 200
    for top in ("lance_catalog$tree", "lance_catalog$db1$sub"):
        dropped = catalog.client.post(f"/v1/namespace/{top}/drop", json={"behavior": "CASCADE"}, headers=alice)
        assert dropped.status_code == 200, dropped.text
    if layout == "recreated":
        assert catalog.create_in_the_estate("bob", "tree").status_code == 200
    return catalog


@pytest.mark.parametrize(
    ("cascaded", "caller", "namespace", "status", "code"),
    [
        pytest.param("recoverable", "alice", "lance_catalog$tree", 404, NAMESPACE_NOT_FOUND, id="a-dropped-top-is-not-found-to-who-holds-it-in-the-trash"),
        pytest.param("recoverable", "alice", "lance_catalog$tree$kids", 404, NAMESPACE_NOT_FOUND, id="its-child-is-not-found-to-who-holds-it-in-the-trash"),
        pytest.param(
            "destroyed", "bob", "lance_catalog$db1$sub$leaf", 404, NAMESPACE_NOT_FOUND, id="a-destroyed-child-is-not-found-to-a-reader-of-what-still-stands"
        ),
        pytest.param("recoverable", "carol", "lance_catalog$tree$kids", 403, PERMISSION_DENIED, id="a-caller-who-held-nothing-learns-nothing"),
        pytest.param("destroyed", "bob", "lance_catalog$nosuch", 404, NAMESPACE_NOT_FOUND, id="a-name-directly-in-a-warehouse-is-answered-from-the-warehouse"),
        pytest.param(
            "recreated",
            "alice",
            "lance_catalog$tree$kids",
            404,
            NAMESPACE_NOT_FOUND,
            id="a-trashed-grant-answers-alike-whether-or-not-its-name-was-recreated-since",
        ),
    ],
    indirect=["cascaded"],
)
def test_a_namespace_a_cascade_dropped_is_not_found_to_a_caller_who_held_a_right_above_it(
    cascaded: Any, caller: str, namespace: str, status: int, code: int
) -> None:
    answered = cascaded.client.post(f"/v1/namespace/{namespace}/describe", json={}, headers=cascaded.bearer(caller))

    assert (answered.status_code, answered.json()["code"]) == (status, code), answered.text


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("lance_catalog$db1", id="a-namespace-that-exists"),
        pytest.param("lance_catalog$ghost", id="an-absent-namespace-in-the-same-warehouse"),
        pytest.param("nowarehouse$db1", id="a-namespace-in-a-warehouse-that-does-not-exist"),
    ],
)
def test_a_caller_holding_nothing_on_a_warehouse_learns_neither_its_names_nor_whether_it_exists(estate: Any, name: str) -> None:
    """Carol holds nothing on the estate's warehouse, and there is no warehouse `nowarehouse`."""
    answered = estate.client.post(f"/v1/namespace/{name}/describe", json={}, headers=estate.bearer("carol"))

    assert answered.status_code == 403
    assert answered.headers["content-type"] == "application/problem+json"
    # `instance` is the request's own trace id, which says nothing about the object.
    assert {key: value for key, value in answered.json().items() if key != "instance"} == {
        "type": "https://lance.org/problems/permissiondeniederror",
        "title": "PermissionDeniedError",
        "status": 403,
        "detail": f"can_get_metadata required on namespace:{name}",
        "code": PERMISSION_DENIED,
        "error": f"can_get_metadata required on namespace:{name}",
    }


def test_a_door_served_under_a_root_path_is_decided_like_any_other(estate: Any) -> None:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    """Under uvicorn's `--root-path` every request path begins with the prefix, while the route is matched without it, so
    the guard has to read the path without it too. Carol holds nothing."""
    prefixed = TestClient(estate.client.app, root_path="/api/catalog")
    # On the loop the app's lifespan built its OpenFGA client on.
    prefixed.portal = estate.client.portal

    answered = prefixed.post("/api/catalog/v1/table/lance_catalog$db1$real/count_rows", json={}, headers=estate.bearer("carol"))

    assert answered.status_code == 403, answered.text
    assert answered.json()["code"] == PERMISSION_DENIED
