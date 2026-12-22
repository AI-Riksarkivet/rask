"""The catalog app with authorization on: a loopback Dex signs each caller in, and a real OpenFGA store of the test's own
decides.

A tuple a test relies on is written by the door that writes it in production, or straight to the store where no door does.
"""

import json
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed import fga_ids
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import served_warehouses


if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import Response


#: A table's rows as the create door takes them.
ROWS = encode_arrow_stream(pa.table({"id": pa.array([1, 2], pa.int64())}))
#: The catalog's own account as the chart spells it in `LANCE_OWN_ACCOUNTS`.
CATALOG_ACCOUNT = "kubernetes~system:serviceaccount:rask:rask-sa-catalog"
#: The account the catalog's boot derives from `CATALOG_ACCOUNT` and migrates tuples away from.
FORMER_LINEAGE_USER = fga_ids.user_object("kubernetes~system:serviceaccount:rask:rask-sa-lineage")


class GovernedCatalog:
    """The governed catalog's client, the store deciding for it, and a signed-in caller's headers."""

    #: The Dex connector people sign in through, and the idp id the deployment maps it to.
    CONNECTOR, IDP = "local", "dex"
    #: The estate's own warehouse: every name served from the catalog's own root begins with it.
    ESTATE = "warehouse:lance_catalog"

    def __init__(self, client: TestClient, store: Any, dex_issuer: Any, *, database_url: str | None = None) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore and DexIssuer
        self.client = client
        self.store = store
        self._dex = dex_issuer
        self._database_url = database_url

    def serve_warehouse(self, record: Mapping[str, Any]) -> WarehouseRecord:
        """Provision `record`'s warehouse as its create door does. It writes no tuple: the warehouse's project and grants
        are the test's to write.

        Raises:
            RuntimeError: The catalog was built with no `database_url`.
        """
        from catalog.core.config import get_settings

        if self._database_url is None:
            raise RuntimeError("this catalog was built with no database to arrange a warehouse in")
        return served_warehouses.serve_warehouse(self._database_url, get_settings(), record)

    def person(self, user_id: str) -> str:
        """The OpenFGA user a tuple names the person `user_id` by."""
        return f"user:{self.IDP}~{user_id}"

    def bearer(self, user_id: str, **claims: object) -> dict[str, str]:
        """The headers of a request signed in as `user_id`, its token carrying `claims` beside Dex's own."""
        return {"Authorization": f"Bearer {self._dex.mint(user_id, connector=self.CONNECTOR, audience='lance-catalog', claims=claims)}"}

    def act_as(self, user_id: str) -> None:
        """Sign every later request on `client` in as `user_id`."""
        self.client.headers.update(self.bearer(user_id))

    def ok(self, path: str, user_id: str, **kwargs: Any) -> Any:  # noqa: ANN401 — the request's own keywords, and the door's JSON
        """POST `path` as `user_id` and return the door's JSON, failing the test on anything but a 200.

        `path` is given unencoded: a `#` or a `?` in it is encoded here.
        """
        answer = self.client.post(path.replace("#", "%23").replace("?", "%3F"), headers={**self.bearer(user_id), **kwargs.pop("headers", {})}, **kwargs)
        assert answer.status_code == 200, f"{path}: {answer.status_code} {answer.text}"
        return answer.json()

    def create_table(self, user_id: str, table: str) -> None:
        """Create `table` holding two rows, as `user_id`."""
        self.ok(f"/v1/table/{table}/create", user_id, content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})

    def uuid(self, kind: str, name: str, user_id: str) -> str:
        """The uuid the catalog minted for the table or namespace `name`, read by `user_id`."""
        return str(self.ok(f"/v1/{kind}/{name}/describe", user_id, json={})["properties"]["rask.uuid"])

    def create_in_the_estate(self, user_id: str, name: str) -> Response:
        """Create namespace `lance_catalog$<name>` as `user_id`, who holds `writer` on the estate's warehouse for that alone.

        The grant is withdrawn once the door answers, because a warehouse grant reaches every namespace beneath it.
        """
        with self.holding((self.person(user_id), "writer", self.ESTATE)):
            return self.client.post(f"/v1/namespace/lance_catalog${name}/create", json={}, headers=self.bearer(user_id))

    def naming(self, objects: list[str]) -> dict[str, set[tuple[str, str, str]]]:
        """The tuples that name each of `objects`, as object or as user. An object no tuple names is left out."""
        return StoreTuples(self.store).naming(objects)

    @contextmanager
    def holding(self, *tuples: tuple[str, str, str]) -> Generator[None]:
        """Hold `tuples` in the store during the block."""
        self.store.write(*tuples)
        try:
            yield
        finally:
            self.store.delete(*tuples)


@contextmanager
def governed_catalog_app(  # noqa: PLR0913 - the root conftest's fixtures and the two choices a suite makes
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    database_url: str | None = None,
    **env: str,
) -> Generator[GovernedCatalog]:
    """The governed catalog on a real `dir` namespace at `root`.

    Args:
        database_url: The superuser's URL of the catalog's database, which `GovernedCatalog.serve_warehouse` needs.
        env: Environment variables over the defaults `governed_app` sets.
    """
    with governed_app(openfga_store, dex_issuer, root, monkeypatch, **env) as app, TestClient(app) as client:
        yield GovernedCatalog(client, openfga_store, dex_issuer, database_url=database_url)


@contextmanager
def governed_app(
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    **env: str,
) -> Generator[FastAPI]:
    """The app of `governed_catalog_app`, not started: for a client that reaches it over the wire (`tests.live_server`)."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(root),
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "RASK_OIDC_ENABLED": "true",
        "RASK_OIDC_ISSUER": dex_issuer.issuer,
        "RASK_OIDC_AUDIENCE": "lance-catalog",
        "RASK_OIDC_ALLOW_INSECURE": "true",
        "RASK_OIDC_IDP_ID": GovernedCatalog.IDP,
        "RASK_OIDC_CONNECTORS": json.dumps({GovernedCatalog.CONNECTOR: GovernedCatalog.IDP}),
        "RASK_FGA_ENABLED": "true",
        "RASK_FGA_API_URL": openfga_store.url,
        "RASK_FGA_STORE_ID": openfga_store.store_id,
        "LANCE_OWN_ACCOUNTS": json.dumps([CATALOG_ACCOUNT]),
        **env,
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    try:
        yield app
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


class StoreTuples:
    """What a real OpenFGA store holds: every tuple, and those naming an object."""

    def __init__(self, store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
        self._store = store

    @property
    def tuples(self) -> set[tuple[str, str, str]]:
        return self._store.tuples()

    def naming(self, objects: list[str]) -> dict[str, set[tuple[str, str, str]]]:
        """The tuples that name each of `objects`, as object or as user. An object no tuple names is left out."""
        held = self.tuples
        named = {obj: {t for t in held if obj in (t[0], t[2])} for obj in objects}
        return {obj: tuples for obj, tuples in named.items() if tuples}

    def write(self, *tuples: tuple[str, str, str]) -> None:
        """Write `tuples` straight to the store, past every door."""
        self._store.write(*tuples)

    def delete(self, *tuples: tuple[str, str, str]) -> None:
        """Delete `tuples` straight from the store, past every door."""
        self._store.delete(*tuples)
