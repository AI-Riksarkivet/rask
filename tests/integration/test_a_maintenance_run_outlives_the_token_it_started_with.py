"""`scripts/maintain_due_tables.py` signs each request with the token its file holds at that moment.

A run may last longer than a token, and whoever issues the token replaces the file meanwhile.
"""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import lance
import lance_namespace
import pyarrow as pa
import pytest

from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.maintenance_due import CompactionDue, CompactJob, DueRecord
from tests import seeding
from tests.integration.live_catalog import live_catalog
from tests.postgres_server import PostgresDatabase
from tests.script_module import script


_TABLE = "lance_catalog$db$t"
_ROWS = pa.table({"id": pa.array([1, 2], pa.int64())})


def _signed_in(url: str, token: str) -> lance_namespace.LanceNamespace:
    return lance_namespace.connect("rest", {"uri": url, "headers.Authorization": f"Bearer {token}"})


def test_a_token_replaced_after_the_list_is_read_signs_the_jobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    catalog_database: PostgresDatabase,
) -> None:
    """Each token is another person's here, so no token has to run out: `lister` may read the list and not the table."""
    tokens = {name: dex_issuer.mint(name, connector="local", audience="lance-catalog") for name in ("alice", "lister", "runner")}
    env = {
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "RASK_OIDC_ENABLED": "true",
        "RASK_OIDC_ISSUER": dex_issuer.issuer,
        "RASK_OIDC_AUDIENCE": "lance-catalog",
        "RASK_OIDC_ALLOW_INSECURE": "true",
        "RASK_OIDC_IDP_ID": "dex",
        "RASK_OIDC_CONNECTORS": json.dumps({"local": "dex"}),
        "RASK_FGA_ENABLED": "true",
        "RASK_FGA_API_URL": openfga_store.url,
        "RASK_FGA_STORE_ID": openfga_store.store_id,
    }
    openfga_store.write(("user:dex~alice", "writer", "warehouse:lance_catalog"))
    token_file = tmp_path / "token"
    token_file.write_text(tokens["lister"])
    maintain = script("maintain_due_tables", monkeypatch)
    listing = maintain.due_tables

    def _listed_then_replaced(*args: object) -> object:
        listed = listing(*args)
        token_file.write_text(tokens["runner"])
        return listed

    monkeypatch.setattr(maintain, "due_tables", _listed_then_replaced)
    with live_catalog(tmp_path / "catalog", monkeypatch, **env) as url:
        alice = _signed_in(url, tokens["alice"])
        alice.create_namespace(lance_namespace.CreateNamespaceRequest(id=["lance_catalog", "db"]))
        table_id: list[str] = [*_TABLE.split("$")]
        lance.write_dataset(_ROWS, namespace_client=alice, table_id=table_id, mode="create", data_storage_version="2.2", enable_stable_row_ids=True)
        lance.write_dataset(_ROWS, namespace_client=alice, table_id=table_id, mode="append")
        described = alice.describe_table(lance_namespace.DescribeTableRequest(id=table_id))
        table_uuid = (described.properties or {})[UUID_PROPERTY]
        due = CompactionDue(fragments=2, candidate_fragments=2, tasks=1)
        seeding.put_due(
            catalog_database.url,
            DueRecord(
                table=_TABLE,
                uuid=table_uuid,
                location=str(described.location),
                version=2,
                compaction=due,
                jobs=[CompactJob(table=_TABLE)],
                evaluated_at=datetime.now(UTC),
            ),
        )
        openfga_store.write(
            ("user:dex~lister", "maintainer", f"table:{table_uuid}"),
            ("user:dex~runner", "maintainer", f"table:{table_uuid}"),
            ("user:dex~runner", "reader", f"table:{table_uuid}"),
        )
        monkeypatch.setattr(sys, "argv", ["maintain_due_tables.py", "--catalog-url", url, "--token-file", str(token_file)])

        code = maintain.main()

        assert (code, len(lance.dataset(namespace_client=alice, table_id=table_id).get_fragments())) == (0, 1)
