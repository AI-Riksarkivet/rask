"""A listing costs what it answers, not what the estate holds, and a caller learns no name it may not see.

Requests are counted, never timed. OpenFGA is real, and the store is a moto server behind a counting proxy.
"""

import base64
import uuid
from collections.abc import Iterator
from typing import Any, Final
from urllib.parse import unquote

import boto3
import psycopg
import pytest
from openfga_sdk import OpenFgaClient
from openfga_sdk.exceptions import ApiException
from openfga_sdk.models.list_objects_response import ListObjectsResponse

from catalog.api import timers
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.process.health import HealthWatch
from tests import seeding
from tests.governed_catalog import ROWS, GovernedCatalog, governed_catalog_app
from tests.integration.store_requests import CountedStore, counted
from tests.postgres_server import PostgresDatabase


WAREHOUSE: Final = "acme-listing"
TABLES, SPACES = f"{WAREHOUSE}$tables", f"{WAREHOUSE}$spaces"

#: Tables no test's caller may see, more than two requests judge.
HIDDEN: Final = 2500
_MOST_A_REQUEST: Final = 1000


@pytest.fixture
def on_a_counted_store(
    openfga_store: Any,  # noqa: ANN401 — the root conftest's store
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's issuer
    catalog_database: PostgresDatabase,
    moto_url: str,
    tmp_path: Any,  # noqa: ANN401 — pytest's own
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[GovernedCatalog, CountedStore]]:
    """The governed catalog with every store request counted. Neither its timers nor its readiness watch run, since both read
    the store beside the requests a test counts."""
    monkeypatch.setattr(timers, "catalog_timers", lambda _settings: {})
    monkeypatch.setattr(HealthWatch, "watch", lambda _watch, _loops: None)
    estate = f"estate-{uuid.uuid4().hex[:8]}"
    s3 = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    for bucket in (estate, WAREHOUSE):
        s3.create_bucket(Bucket=bucket)
    with (
        counted(moto_url) as store,
        governed_catalog_app(
            openfga_store, dex_issuer, tmp_path, monkeypatch, LANCE_S3_ENDPOINT=store.url, LANCE_REST_ROOT=f"s3://{estate}", database_url=catalog_database.url
        ) as catalog,
    ):
        catalog.serve_warehouse({"id": WAREHOUSE, "project": "acme"})
        catalog.store.write((catalog.person("alice"), "owner", f"warehouse:{WAREHOUSE}"))
        for namespace in (TABLES, SPACES):
            catalog.ok(f"/v1/namespace/{namespace}/create", "alice", json={})
        yield catalog, store


def _listed(catalog: GovernedCatalog, path: str, key: str, names: list[str]) -> int:
    """How many tables or namespaces a door answers: a listing by itself, any other door for `names`."""
    asked: dict[str, dict[str, Any]] = {
        _DECIDES: {"user": "dex~alice", "relation": "can_read_data", "tables": names},
        _SELF_VIEW: {"items": [{"kind": "table", "id": name, "relations": ["can_drop"]} for name in names]},
    }
    if path in asked:
        return len(catalog.ok(path, "alice", json=asked[path])[key])
    answer = catalog.client.get(path, headers=catalog.bearer("alice"))
    assert answer.status_code == 200, answer.text
    return len(answer.json()[key])


_ONE_TABLE: Final = f"/v1/table/{TABLES}${{}}/create"
#: Leaves out the tables never written to, which only each table's storage tells.
_WRITTEN: Final = "?include_declared=false"
_DECIDES, _SELF_VIEW = "/management/v1/decisions/check", "/management/v1/access/my-permissions"


@pytest.mark.parametrize(
    ("path", "key", "made", "answered", "more"),
    [
        pytest.param(f"/v1/namespace/{TABLES}/table/list", "tables", _ONE_TABLE, [2, 10], 0, id="a-namespaces-tables"),
        pytest.param("/v1/table", "tables", _ONE_TABLE, [2, 10], 0, id="every-warehouses-tables"),
        pytest.param(f"/v1/namespace/{SPACES}/list", "namespaces", f"/v1/namespace/{SPACES}${{}}/create", [2, 10], 0, id="a-namespaces-namespaces"),
        pytest.param(f"/v1/namespace/{TABLES}/table/list{_WRITTEN}", "tables", _ONE_TABLE, [2, 10], 8, id="a-namespaces-written-tables"),
        pytest.param(f"/v1/table{_WRITTEN}&limit=2", "tables", _ONE_TABLE, [2, 2], 0, id="every-warehouses-written-tables"),
        pytest.param(_DECIDES, "tables", _ONE_TABLE, [2, 10], 0, id="a-decision-on-tables-by-name"),
        pytest.param(_SELF_VIEW, "results", _ONE_TABLE, [2, 10], 0, id="the-callers-permissions-on-tables-by-name"),
    ],
)
def test_a_door_asks_the_store_only_what_its_answer_depends_on_when_more_tables_or_namespaces_stand(  # noqa: PLR0913 — the catalog and the case
    on_a_counted_store: tuple[GovernedCatalog, CountedStore], path: str, key: str, made: str, answered: list[int], more: int
) -> None:
    """`more` is what the ten ask beyond the two: one look at each table's storage where the listing depends on it."""
    catalog, store = on_a_counted_store
    found: list[int] = []
    asked: list[int] = []
    for first, following in ((0, 2), (2, 10)):
        for number in range(first, following):
            body: dict[str, Any] = {"content": ROWS, "headers": {"content-type": ARROW_STREAM_MEDIA_TYPE}} if made == _ONE_TABLE else {"json": {}}
            catalog.ok(made.format(f"o{number}"), "alice", **body)
        names = [f"{TABLES}$o{number}" for number in range(following)]
        _listed(catalog, path, key, names)  # The first listing after a write reads the store for what the cache lacks.
        store.taken()
        found.append(_listed(catalog, path, key, names))
        asked.append(len(store.taken()))

    assert (found, asked[1] - asked[0]) == (answered, more), asked


@pytest.fixture
def asked_of_openfga(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[tuple[str, str]]]:
    """The type of each list OpenFGA is asked for, and the relation and object of each check, alone or in a batch."""
    lists: list[str] = []
    checks: list[tuple[str, str]] = []
    list_objects, check, batch_check = OpenFgaClient.list_objects, OpenFgaClient.check, OpenFgaClient.batch_check

    async def listing(client: OpenFgaClient, body: Any, options: Any = None) -> Any:  # noqa: ANN401 — the SDK call's own arguments
        lists.append(body.type)
        return await list_objects(client, body, options)

    async def checking(client: OpenFgaClient, body: Any, options: Any = None) -> Any:  # noqa: ANN401 — the SDK call's own arguments
        checks.append((body.relation, body.object))
        return await check(client, body, options)

    async def batch_checking(client: OpenFgaClient, body: Any, options: Any = None) -> Any:  # noqa: ANN401 — the SDK call's own arguments
        checks.extend((item.relation, item.object) for item in body.checks)
        return await batch_check(client, body, options)

    monkeypatch.setattr(OpenFgaClient, "list_objects", listing)
    monkeypatch.setattr(OpenFgaClient, "check", checking)
    monkeypatch.setattr(OpenFgaClient, "batch_check", batch_checking)
    return lists, checks


#: The namespaces in the trash of `open-wh`, by the order of their names.
_DROPPED: Final = tuple(f"00000000-0000-4000-8000-00000000000{number}" for number in (1, 2, 3))


@pytest.mark.parametrize(
    ("path", "answered", "lists", "checks"),
    [
        pytest.param("/v1/namespace/$/list", {"namespaces": ["open-wh"]}, ["warehouse"], [], id="the-root"),
        pytest.param("/management/v1/warehouses", {"warehouses": ["open-wh"]}, ["warehouse"], [], id="the-warehouses"),
        # A member is shown the whole project, and anyone else the warehouses in the second list.
        pytest.param(
            "/management/v1/projects",
            {"projects": ["acme"]},
            ["project", "warehouse"],
            [("can_list_all_projects", "estate:rask"), ("member", "project:acme")],
            id="the-projects",
        ),
        # The check and the first list are of the warehouse, which the door asks about before it lists.
        pytest.param(
            "/v1/namespace/open-wh/list",
            {"namespaces": ["ns"]},
            ["warehouse", "namespace"],
            [("visible_from_above", "warehouse:open-wh")],
            id="a-warehouses-namespaces",
        ),
        # A page of two judges the three dropped namespaces in two batches.
        pytest.param(
            "/management/v1/warehouses/open-wh/trash?limit=2",
            {"objects": ["open-wh$dropped3"]},
            ["warehouse", "namespace"],
            [("visible_from_above", obj) for obj in ("warehouse:open-wh", *(f"namespace:{dropped}" for dropped in _DROPPED))],
            id="a-warehouses-trash",
        ),
    ],
)
def test_a_listing_of_containers_is_decided_by_one_list_of_what_the_caller_sees(  # noqa: PLR0913 — the catalog and the case
    governed_catalog: GovernedCatalog,
    catalog_database: PostgresDatabase,
    asked_of_openfga: tuple[list[str], list[tuple[str, str]]],
    path: str,
    answered: dict[str, list[str]],
    lists: list[str],
    checks: list[tuple[str, str]],
) -> None:
    """dave reads one table, `open-wh$ns$t`, and sees nothing of its warehouse's other namespace or of the other warehouse.

    Of the three dropped namespaces they see the last, through a table in it that they read.
    """
    for warehouse in ("closed-wh", "open-wh"):
        governed_catalog.serve_warehouse({"id": warehouse, "project": "acme"})
        governed_catalog.store.write(
            ("project:acme", "project", f"warehouse:{warehouse}"),
            (f"warehouse:{warehouse}", "child", "project:acme"),
            (governed_catalog.person("alice"), "owner", f"warehouse:{warehouse}"),
        )
    for namespace in ("open-wh$ns", "open-wh$other"):
        governed_catalog.ok(f"/v1/namespace/{namespace}/create", "alice", json={})
    governed_catalog.create_table("alice", "open-wh$ns$t")
    for number, dropped in enumerate(_DROPPED, start=1):
        seeding.put_trash(catalog_database.url, dropped, name=f"open-wh$dropped{number}", kind="namespace")
    governed_catalog.store.write(
        (governed_catalog.person("dave"), "reader", f"table:{governed_catalog.uuid('table', 'open-wh$ns$t', 'alice')}"),
        (governed_catalog.person("dave"), "reader", "table:in-the-last"),
        ("table:in-the-last", "child", f"namespace:{_DROPPED[-1]}"),
    )
    listed, checked = asked_of_openfga
    listed.clear()
    checked.clear()

    answer = governed_catalog.client.get(path, headers=governed_catalog.bearer("dave"))

    assert answer.status_code == 200, answer.text
    [(key, names)] = answered.items()
    field = {"warehouses": "id", "projects": "project", "objects": "id"}.get(key)
    assert [item if field is None else item[field] for item in answer.json()[key]] == names
    assert (listed, checked) == (lists, checks)


async def _unanswered(*_args: Any, **_kwargs: Any) -> ListObjectsResponse:  # noqa: ANN401 — the SDK call's own arguments
    raise ApiException(status=503, reason="Service Unavailable")


def _tells(token: str, told: str) -> bool:
    """Whether a page token, as sent or read as base64, holds `told`."""
    padded = token + "=" * (-len(token) % 4)
    read = base64.urlsafe_b64decode(padded.encode()).decode("latin-1") if token.replace("-", "").replace("_", "").rstrip("=").isalnum() else ""
    return any(told in text for text in (token, unquote(token), read))


@pytest.mark.parametrize(
    ("narrowed", "most_judged"),
    [
        pytest.param(True, 3, id="openfga-lists-what-the-caller-sees"),
        pytest.param(False, _MOST_A_REQUEST, id="openfga-gives-no-list"),
    ],
)
def test_a_caller_who_sees_little_is_answered_in_bounded_checks_and_is_told_no_hidden_name(
    governed_catalog: GovernedCatalog,
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    narrowed: bool,  # noqa: FBT001 — the case
    most_judged: int,
) -> None:
    """bob sees one table before `HIDDEN` others, one among them and one after them all."""
    for warehouse in ("first", "middle", "secret", "zlast"):
        seeding.put_warehouse(catalog_database.url, {"id": warehouse, "project": "acme"})
    with psycopg.connect(catalog_database.url, autocommit=True) as rows:
        rows.execute(
            "INSERT INTO rask.governed_objects (object_uuid, kind, name, claimed_path, catalog_laid_out) "
            "SELECT gen_random_uuid(), 'table', name, 's3://' || replace(name, '$', '/'), true FROM ("
            "SELECT 'secret$n$t' || lpad(g::text, 5, '0') AS name FROM generate_series(1, %s) AS g "
            "UNION ALL VALUES ('first$n$mine'), ('secret$n$t01200mine'), ('zlast$n$mine')) AS named",
            (HIDDEN,),
        )
        mine = rows.execute("SELECT object_uuid FROM rask.governed_objects WHERE name LIKE '%mine'").fetchall()
    # The last is a grant on an id no table has.
    governed_catalog.store.write(*((governed_catalog.person("bob"), "reader", f"table:{found}") for (found,) in [*mine, ("not-a-uuid",)]))
    checks: list[int] = []
    asked = OpenFgaClient.batch_check

    async def counting(self: OpenFgaClient, body: Any, options: Any = None) -> Any:  # noqa: ANN401 — the SDK call's own arguments
        checks.append(len(body.checks))
        return await asked(self, body, options)

    monkeypatch.setattr(OpenFgaClient, "batch_check", counting)
    if not narrowed:
        monkeypatch.setattr(OpenFgaClient, "list_objects", _unanswered)

    found, tokens, judged, params = [], [], [], {"limit": "2"}
    while True:
        checks.clear()
        page = governed_catalog.client.get("/management/v1/tables", params=params, headers=governed_catalog.bearer("bob")).json()
        judged.append(sum(checks))
        found += [table["name"] for table in page["tables"]]
        if (token := page.get("page_token")) is None:
            break
        tokens.append(token)
        params["page_token"] = token

    assert found == ["first$n$mine", "secret$n$t01200mine", "zlast$n$mine"]
    assert max(judged) <= most_judged, judged
    assert tokens, "the listing ended in one page, so no token was read"
    # Every hidden name begins with the warehouse `secret`, and no visible one that ends a page does.
    assert not [token for token in tokens if _tells(token, "secret")]
