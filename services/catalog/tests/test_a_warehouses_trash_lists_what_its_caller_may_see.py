"""A warehouse's trash lists each trashed table and namespace its caller holds a grant on, and nothing else ([[LH-556]]).

`GET /management/v1/warehouses/{warehouse_id}/trash` answers every recoverable drop under the warehouse, so a caller who
has lost a dropped object's name finds it again, with its kind, the name it held, its uuid (which an undrop names when
several held one name) and its deadline. It asks `can_get_metadata` on each trashed object's own uuid, as the undrop and
tasks doors ask on the one they are addressed by, and fills its page from what the caller may see; another warehouse's
trash is never in it. `?namespace=` lists what was dropped beneath that name.

Against the catalog as deployed, a loopback Dex signing callers in and a real OpenFGA deciding on a
store of the test's own ([[LH-235]]).
"""

from datetime import UTC
from typing import Any

import pyarrow as pa
import pytest

from catalog.api.dependencies import request_settings
from catalog.core.config import get_settings
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.postgres_server import PostgresDatabase


PROJECT, HERE, ELSEWHERE = "acme", "wh-here", "wh-elsewhere"
#: acme's admin, who made everything; bob, granted one table.
ADMIN, READER = "alice", "bob"


def _ok(catalog: Any, method: str, path: str, **kwargs: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog and the request's keywords
    answer = catalog.client.request(method, path, headers={**catalog.bearer(ADMIN), **kwargs.pop("headers", {})}, **kwargs)
    assert answer.status_code == 200, f"{path}: {answer.status_code} {answer.text}"
    return answer


def _table(catalog: Any, name: str) -> str:  # noqa: ANN401 — the conftest's GovernedCatalog
    """``name`` created with one row; the uuid the catalog minted for it."""
    body = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    _ok(catalog, "POST", f"/v1/table/{name}/create", content=body, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    return str(_ok(catalog, "POST", f"/v1/table/{name}/describe", json={}).json()["properties"][UUID_PROPERTY])


@pytest.fixture
def estate(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> tuple[Any, dict[str, str]]:
    """acme's two warehouses, each on its bucket as its create door provisions one, alice its admin.

    In ``wh-here``: ``sales``, from which ``sales$mine`` and ``sales$shared`` (bob reads it) were dropped, and ``gone``, a
    namespace dropped with its table ``gone$t``. In ``wh-elsewhere``: ``far``, from which ``far$t`` was dropped. Answers the
    catalog and each dropped object's uuid by its name inside its warehouse.
    """
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    catalog = request.getfixturevalue("governed_catalog")
    catalog.store.write((catalog.person(ADMIN), "admin", "estate:rask"))
    _ok(catalog, "POST", "/management/v1/projects", json={"id": PROJECT})
    for warehouse in (HERE, ELSEWHERE):
        catalog.serve_warehouse({"id": warehouse, "project": PROJECT})
        catalog.store.write((f"project:{PROJECT}", "project", f"warehouse:{warehouse}"))
    for name in (f"{HERE}$sales", f"{HERE}$gone", f"{ELSEWHERE}$far"):
        _ok(catalog, "POST", f"/v1/namespace/{name}/create", json={})
    uuids = {
        name: _table(catalog, f"{warehouse}${name}")
        for warehouse, name in ((HERE, "sales$mine"), (HERE, "sales$shared"), (HERE, "gone$t"), (ELSEWHERE, "far$t"))
    }
    uuids["gone"] = str(_ok(catalog, "POST", f"/v1/namespace/{HERE}$gone/describe", json={}).json()["properties"][UUID_PROPERTY])
    _ok(catalog, "POST", f"/management/v1/table/{HERE}$sales$shared/access/grant", json={"user": catalog.person(READER), "relation": "reader"})
    for name in (f"{HERE}$sales$mine", f"{HERE}$sales$shared", f"{ELSEWHERE}$far$t"):
        _ok(catalog, "POST", f"/v1/table/{name}/drop", json={})
    _ok(catalog, "POST", f"/v1/namespace/{HERE}$gone/drop", json={"behavior": "Cascade"})
    return catalog, uuids


def _listed(catalog: Any, caller: str, namespace: str | None) -> list[tuple[str, str, str]]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """Every entry the trash answers ``caller``, walked a page of one at a time, as ``(kind, name, uuid)``.

    Bounded at one page per trash record the estate holds, plus the last: a cursor that does not advance fails the walk.
    """
    entries: list[tuple[str, str, str]] = []
    params: dict[str, str | int] = {"limit": 1} | ({"namespace": namespace} if namespace else {})
    for _ in range(6):
        page = catalog.client.get(f"/management/v1/warehouses/{HERE}/trash", params=params, headers=catalog.bearer(caller))
        assert page.status_code == 200, page.text
        body = page.json()
        assert all(entry["expires_at"] > entry["dropped_at"] and entry["expired"] is False for entry in body["objects"]), body
        entries += [(entry["kind"], entry["id"], entry["uuid"]) for entry in body["objects"]]
        if not body.get("page_token"):
            return entries
        params["page_token"] = body["page_token"]
    raise AssertionError(f"the listing did not end within six pages: {entries}")


#: Every drop under ``wh-here``, as ``(kind, name, the name its uuid is kept under)``.
EVERY_DROP_HERE = [
    ("namespace", f"{HERE}$gone", "gone"),
    ("table", f"{HERE}$sales$mine", "sales$mine"),
    ("table", f"{HERE}$sales$shared", "sales$shared"),
    ("table", f"{HERE}$gone$t", "gone$t"),
]


@pytest.mark.parametrize(
    ("caller", "namespace", "authorized", "expected"),
    [
        pytest.param(ADMIN, None, True, EVERY_DROP_HERE, id="its-admin-sees-every-drop-under-it"),
        pytest.param(ADMIN, f"{HERE}$gone", True, [("table", f"{HERE}$gone$t", "gone$t")], id="a-namespace-lists-what-was-dropped-beneath-it"),
        pytest.param(READER, None, True, [("table", f"{HERE}$sales$shared", "sales$shared")], id="a-reader-sees-only-the-table-granted"),
        pytest.param(READER, None, False, EVERY_DROP_HERE, id="with-authorization-off-every-drop-under-it-is-listed"),
    ],
)
def test_the_trash_lists_exactly_the_drops_its_caller_holds_a_grant_on(
    estate: tuple[Any, dict[str, str]], caller: str, namespace: str | None, authorized: bool, expected: list[tuple[str, str, str]]
) -> None:
    catalog, uuids = estate
    if not authorized:
        ungoverned = get_settings().model_copy(update={"fga_enabled": False})
        catalog.client.app.dependency_overrides[request_settings] = lambda: ungoverned

    listed = _listed(catalog, caller, namespace)

    assert sorted(listed) == sorted((kind, name, uuids[key]) for kind, name, key in expected)


def test_each_drop_time_is_answered_as_its_row_keeps_it(estate: tuple[Any, dict[str, str]], catalog_database: PostgresDatabase) -> None:
    """A drop's two instants are answered as ``isoformat`` text in UTC (``+00:00``, not ``Z``), to the microsecond its
    row keeps."""
    catalog, uuids = estate
    kept = seeding.read_trash(catalog_database.url, uuids["sales$shared"])
    assert kept is not None

    body = _ok(catalog, "GET", f"/management/v1/warehouses/{HERE}/trash", params={"namespace": f"{HERE}$sales"}).json()

    answered = {entry["uuid"]: (entry["dropped_at"], entry["expires_at"], entry["expired"]) for entry in body["objects"]}
    assert answered[uuids["sales$shared"]] == (kept["dropped_at"].astimezone(UTC).isoformat(), kept["deadline"].astimezone(UTC).isoformat(), False)
    assert all(text.endswith("+00:00") for dropped, expires, _ in answered.values() for text in (dropped, expires))


@pytest.mark.parametrize(
    ("params", "answer"),
    [
        pytest.param({"page_token": "not a token"}, (400, 13), id="a-token-the-listing-did-not-give-is-refused"),
        pytest.param({"page_token": f"{HERE}$gone\x00 00000000-0000-0000-0000-000000000000"}, (400, 13), id="a-token-holding-a-nul-is-refused"),
        pytest.param({"namespace": f"{HERE}$go\x00ne"}, (200, []), id="a-namespace-holding-a-nul-holds-no-drop"),
    ],
)
def test_what_names_no_drop_is_answered_without_reaching_the_database(
    estate: tuple[Any, dict[str, str]], params: dict[str, str], answer: tuple[int, Any]
) -> None:
    """A page token resumes after a name and a uuid the listing gave, and no name holds a NUL, which Postgres text cannot
    carry either: such a token is refused as the spec's invalid input, and such a namespace holds nothing."""
    catalog, _uuids = estate

    page = catalog.client.get(f"/management/v1/warehouses/{HERE}/trash", params=params, headers=catalog.bearer(ADMIN))

    assert (page.status_code, page.json()["code"] if page.status_code == 400 else page.json()["objects"]) == answer, page.text
