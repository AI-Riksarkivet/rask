#!/usr/bin/env python3
"""Run each table's due compactions and index updates by hand, through the catalog.

The catalog lists what is due but runs neither (ADR 0162). An estate schedules its own job for that
(`docs/MAINTENANCE-JOBS.md`); this is for a development estate that has none. A table's jobs run in the order listed and
stop at the first that fails, and the next table goes on.

    uv run python scripts/maintain_due_tables.py --token-file <a file holding the person's OIDC id_token>
    uv run python scripts/maintain_due_tables.py --catalog-url http://localhost:8080/api/catalog --only 'acme$raw'

`MAINTAIN_CATALOG_URL` sets the default catalog. The token comes from a file because other processes of the same user can read an argument or the environment.
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Annotated, Final, Literal, override

import httpx
import lance
import lance_namespace
from lance.namespace import DynamicContextProvider, RestNamespace
from lance.optimize import Compaction, CompactionOptions
from pydantic import BaseModel, ConfigDict, Field


_DELIMITER: Final = "$"
#: The catalog allows at most 1000.
_PAGE: Final = 100
_TIMEOUT_SECONDS: Final = 60.0


class CompactJob(BaseModel):
    """A `compact` job, with Lance's own options."""

    model_config = ConfigDict(extra="forbid")

    table: str
    operation: Literal["compact"]
    options: CompactionOptions = Field(default_factory=lambda: CompactionOptions())


class OptimizeIndicesOptions(BaseModel):
    """The keywords `optimize_indices` takes."""

    model_config = ConfigDict(extra="forbid")

    index_names: list[str] | None = None
    num_indices_to_merge: int | None = None
    retrain: bool | None = None


class OptimizeIndicesJob(BaseModel):
    """An `optimize_indices` job."""

    model_config = ConfigDict(extra="forbid")

    table: str
    operation: Literal["optimize_indices"]
    options: OptimizeIndicesOptions = Field(default_factory=OptimizeIndicesOptions)


type Job = Annotated[CompactJob | OptimizeIndicesJob, Field(discriminator="operation")]


class DueTable(BaseModel):
    """One table of the due list and its jobs, in order."""

    model_config = ConfigDict(extra="ignore")

    table: str
    jobs: list[Job] = Field(default_factory=list)


class DuePage(BaseModel):
    """One page of the due list."""

    model_config = ConfigDict(extra="ignore")

    tables: list[DueTable] = Field(default_factory=list)
    page_token: str | None = None


class TokenFile(DynamicContextProvider):
    """Signs each request with the token the file holds at that moment, so a run may last longer than one token.

    No file signs nothing.
    """

    def __init__(self, path: Path | None) -> None:
        self._path = path

    def _headers(self) -> dict[str, str]:
        token = self._path.read_text(encoding="utf-8").strip() if self._path is not None else ""
        return {"Authorization": f"Bearer {token}"} if token else {}

    def sign(self, request: httpx.Request) -> httpx.Request:
        """The auth hook of an `httpx` client."""
        request.headers.update(self._headers())
        return request

    @override
    def provide_context(self, info: dict[str, str]) -> dict[str, str]:
        """What Lance asks before each request to the catalog. It silently drops a key not spelled `headers.<name>`."""
        return {f"headers.{name}": value for name, value in self._headers().items()}


def due_tables(client: httpx.Client) -> list[DueTable]:
    """Every table the due list shows this caller."""
    tables: list[DueTable] = []
    token: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": _PAGE, **({"page_token": token} if token else {})}
        answer = client.get("/management/v1/maintenance/due", params=params)
        answer.raise_for_status()
        page = DuePage.model_validate(answer.json())
        tables.extend(page.tables)
        if not page.page_token:
            return tables
        token = page.page_token


def run_job(namespace: lance_namespace.LanceNamespace, job: CompactJob | OptimizeIndicesJob) -> None:
    """Run one job on its table. Opening it through `namespace` makes the catalog judge each commit."""
    dataset = lance.dataset(namespace_client=namespace, table_id=job.table.split(_DELIMITER))
    match job:
        case CompactJob():
            plan = Compaction.plan(dataset, job.options)
            if plan.tasks:
                Compaction.commit(dataset, [task.execute(dataset) for task in plan.tasks])
        case OptimizeIndicesJob():
            dataset.optimize.optimize_indices(**job.options.model_dump(exclude_none=True))


def fragments(namespace: lance_namespace.LanceNamespace, table: str) -> int:
    """How many fragments `table` has now."""
    return len(lance.dataset(namespace_client=namespace, table_id=table.split(_DELIMITER)).get_fragments())


def main() -> int:
    """Run every chosen table's jobs, and answer 1 when any failed."""
    parser = argparse.ArgumentParser(description="Run each table's due maintenance jobs through the catalog's doors.")
    parser.add_argument("--catalog-url", default=os.environ.get("MAINTAIN_CATALOG_URL", "http://localhost:8080/api/catalog"))
    parser.add_argument("--token-file", type=Path, help="a file holding the caller's OIDC bearer (none = auth off)")
    parser.add_argument(
        "--only",
        default="",
        help="maintain only the tables under this warehouse or namespace, named in full from the warehouse, e.g. 'lance_catalog$provenance'",
    )
    args = parser.parse_args()
    token = TokenFile(args.token_file)
    catalog_url = args.catalog_url.rstrip("/")

    with httpx.Client(base_url=catalog_url, auth=token.sign, timeout=_TIMEOUT_SECONDS) as client:
        listed = due_tables(client)
    chosen = [due for due in listed if due.jobs and (not args.only or due.table.startswith(f"{args.only}{_DELIMITER}"))]
    print(f"due list: {len(listed)} tables, {len(chosen)} to maintain")
    namespace = RestNamespace(uri=catalog_url, context_provider=token)
    failed = 0
    for due in chosen:
        step = "open"
        try:
            before = fragments(namespace, due.table)
            for job in due.jobs:
                step = job.operation
                run_job(namespace, job)
                print(f"  ran       {due.table} {job.operation} {job.model_dump(exclude_none=True)['options']}")
            step = "open"
            print(f"  {due.table}: {before} -> {fragments(namespace, due.table)} fragments")
        except Exception as exc:  # noqa: BLE001 - one table's failure does not stop the others
            failed += 1
            print(f"  FAILED    {due.table} {step}: {type(exc).__name__}: {str(exc)[:300]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
