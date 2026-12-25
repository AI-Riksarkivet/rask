"""The spec writes the root namespace as the delimiter alone, an id with no segments, which no grant can name.

OpenFGA must not be asked about an empty id. The reads of the root that filter every item, or reveal nothing, may skip
the check. Every other action on the root is refused, or any signed-in caller could cascade-drop everything beneath it.
"""

import asyncio
from pathlib import Path
from typing import Any, cast

import lance
import pyarrow as pa
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from lance_namespace import InvalidInputError, PermissionDeniedError

from catalog.api.authz import route_guard
from catalog.api.authz.context import AuthzContext
from tests.callers import person
from tests.catalog_settings import governed_settings
from tests.unit.named_resolver import NamedResolver


_CALLER = person("alice")


def _request(path: str, object_id: str) -> Request:
    """The request as the router hands it to the guard."""
    return Request({"type": "http", "method": "POST", "path": path, "path_params": {"id": object_id}, "headers": []})


def _drive(path: str, object_id: str) -> None:
    """Run the guard with an OpenFGA client that has no methods, so asking OpenFGA anything raises `AttributeError`."""
    asyncio.run(
        route_guard.authorize(
            _request(path, object_id),
            AuthzContext(client=cast(Any, object()), settings=governed_settings(), token=_CALLER),
            resolver=NamedResolver(),
        )
    )


def test_an_empty_id_on_a_table_is_a_typed_refusal() -> None:
    """There is no root table, so a table id with no segments is malformed."""
    with pytest.raises(InvalidInputError, match=r"^table id is empty: '\$' names no table$"):
        _drive("/v1/table/$/describe", "$")


def test_a_drop_of_the_root_is_refused() -> None:
    with pytest.raises(PermissionDeniedError, match=r"^the root namespace names no object, so 'drop' cannot be authorized on it$"):
        _drive("/v1/namespace/$/drop", "$")


def test_a_cascade_drop_of_the_root_is_refused_before_any_table_is_touched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The door refuses it as well, so the root is safe where the catalog runs with authorization off."""
    from catalog.core.config import get_settings

    root = tmp_path / "lance-catalog"
    root.mkdir()
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"file://{root}",
        "LANCE_CONTROL_ROOT": f"file://{tmp_path / 'control'}",
        "LANCE_TRASH_GRACE_DAYS": "1",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_S3_ACCESS_KEY_ID": "x",
        "LANCE_S3_SECRET_ACCESS_KEY": "x",
        "LANCE_S3_ENDPOINT_URL": "http://127.0.0.1:9",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    from catalog.main import app

    lance.write_dataset(pa.table({"id": pa.array([1, 2], pa.int64())}), str(root / "t"), data_storage_version="2.2", enable_stable_row_ids=True)
    try:
        with TestClient(app) as client:
            assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
            assert client.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200

            resp = client.post("/v1/namespace/$/drop?purge=true", json={"behavior": "Cascade"})

            assert resp.status_code == 400, resp.text
            assert client.post("/v1/table/lance_catalog$db$t/exists").status_code == 200, "a refused root drop must leave every table registered"
            # The spec's empty object says that no property is set, and an absent one that the server has no such thing.
            assert client.post("/v1/namespace/$/describe", json={}).json() == {"properties": {}}
            assert lance.dataset(str(root / "t")).count_rows() == 2
    finally:
        get_settings.cache_clear()
