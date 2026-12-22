"""The properties a table is created with are stored on the table.

They are read back from the table, because the answer to the create repeats them whether or not they were stored.
"""

from pathlib import Path

import lance
import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, LanceNamespace, connect

from catalog.services.tables import creation, schema
from lakehouse.storage.options import StorageOptions


@pytest.fixture
def real_ns(tmp_path: object, monkeypatch: pytest.MonkeyPatch) -> LanceNamespace:
    """The directory backend in a temporary directory, with the namespace `db`."""
    monkeypatch.setenv("LANCE_REST_IMPL", "dir")
    monkeypatch.setenv("LANCE_REST_ROOT", str(tmp_path))

    from catalog.core.config import get_settings

    get_settings.cache_clear()  # settings cached by an earlier test have another root
    namespace = connect("dir", {"root": str(tmp_path)})
    namespace.create_namespace(CreateNamespaceRequest(id=["db"]))
    return namespace


def _table() -> pa.Table:
    return pa.table({"id": pa.array([1, 2], pa.int64()), "payload": pa.array(["a", "b"])})


def test_a_property_set_at_create_is_readable_off_the_table(real_ns: LanceNamespace, tmp_path: Path) -> None:
    """They must be stored in the commit that names the writer and its run. A second commit for them would name nobody."""
    run = {"rask.run_id": "run-7", "rask.author": "dex~ana"}
    created = creation.create_table(
        real_ns,
        StorageOptions(),
        ["db", "props_at_create"],
        table=_table(),
        root=str(tmp_path),
        properties={"owner": "team-a", "tier": "served"},
        transaction_properties=run,
    )

    stored = schema.user_schema_metadata(lance.dataset(str(created.response.location)).schema)

    assert stored.get("owner") == "team-a", f"the property never reached the dataset: {stored}"
    assert stored.get("tier") == "served", f"the property never reached the dataset: {stored}"
    dataset = lance.dataset(str(created.response.location))
    carried = [
        (version, dict(transaction.transaction_properties or {}) if (transaction := dataset.read_transaction(version)) else {})
        for version in range(1, dataset.version + 1)
    ]
    unnamed = [version for version, properties in carried if not run.items() <= properties.items()]
    assert not unnamed, f"versions {unnamed} of the create name no run or author: {carried}"


def test_creating_without_properties_writes_no_metadata(real_ns: LanceNamespace, tmp_path: Path) -> None:
    created = creation.create_table(real_ns, StorageOptions(), ["db", "no_props"], table=_table(), root=str(tmp_path))

    assert schema.user_schema_metadata(lance.dataset(str(created.response.location)).schema) == {}
