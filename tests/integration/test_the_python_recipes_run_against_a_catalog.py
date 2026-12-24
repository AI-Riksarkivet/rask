"""The recipes a pipeline writer is given (`docs/getting-started/python.md`), run as published against a served catalog."""

import json
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest
from lance_namespace import DescribeTableRequest, UnauthenticatedError

from tests.governed_catalog import GovernedCatalog, governed_app
from tests.live_server import serve


_PAGE = Path(__file__).parents[2] / "docs/getting-started/python.md"


def test_the_python_recipes_run_as_published(
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each block runs in order on what the ones before it left, as a reader pasting them into one session has it."""
    token_file = tmp_path / "token"

    def sign_in(**claims: object) -> None:
        token_file.write_text(dex_issuer.mint("alice", connector=GovernedCatalog.CONNECTOR, audience="lance-catalog", claims=claims))

    openfga_store.write((f"user:{GovernedCatalog.IDP}~alice", "writer", GovernedCatalog.ESTATE))
    sign_in()
    root = tmp_path / "root"
    with governed_app(openfga_store, dex_issuer, root, monkeypatch) as app, serve(app) as url:
        monkeypatch.setenv("RASK_CATALOG_URL", url)
        monkeypatch.setenv("RASK_TOKEN_FILE", str(token_file))
        monkeypatch.setenv("RASK_WAREHOUSE", GovernedCatalog.ESTATE.removeprefix("warehouse:"))
        page: dict[str, Any] = {"__name__": "recipes"}
        for block in re.findall(r"^```python\n(.*?)^```$", _PAGE.read_text(), re.DOTALL | re.MULTILINE):
            exec(compile(block, str(_PAGE), "exec"), page)  # noqa: S102 — the repository's own page

        catalog, orders, totals = page["catalog"], page["ORDERS"], page["TOTALS"]
        assert page["rows"].to_pylist() == page["amounts"].to_pylist() == [{"id": 1, "amount": 10}, {"id": 2, "amount": 20}]

        table = lance.dataset(namespace_client=catalog, table_id=totals)
        transactions = [table.read_transaction(version["version"]) for version in table.versions()]
        runs = [transaction.transaction_properties or {} for transaction in transactions if transaction is not None]
        assert [(run["rask.job"], json.loads(run["rask.inputs"])) for run in runs] == [("daily-totals", [{"table": orders, "version": 1}])] * 3
        assert (page["inserted"].version, page["resent"].version, page["version"]) == (2, 2, 3)

        # The answer to a commit that landed was lost, and the writer sends it again.
        assert page["commit_once"](page["staged"], totals) == 3
        refused = replace(
            lance.fragment.write_fragments(pa.table({"day": [4], "total": [1]}), table, mode="append", return_transaction=True),
            transaction_properties={
                **page["run"],
                "rask.run_id": str(uuid.uuid4()),
                "rask.inputs": json.dumps([{"table": [*orders[:2], "absent"], "version": 1}]),
            },
        )
        with pytest.raises(OSError, match="may or may not have been applied"):
            page["commit_once"](refused, totals)
        assert sorted(lance.dataset(namespace_client=catalog, table_id=totals).to_table()["day"].to_pylist()) == [1, 2, 3]

        sign_in(exp=1)
        with pytest.raises(UnauthenticatedError):
            catalog.describe_table(DescribeTableRequest(id=orders))
        sign_in()
        gathered = lance.dataset(namespace_client=catalog, table_id=orders)
        assert (gathered.version, sorted(gathered.to_table()["id"].to_pylist())) == (2, [1, 2, 3, 4]), "the workers' rows are one version"
