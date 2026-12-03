#!/usr/bin/env python3
"""Run each table's due maintenance jobs, by hand, through the catalog's doors (ADR 0162, ADR 0174).

The lakehouse builds nothing: maintenance decides what is due on each table, the catalog lists it on
``GET /management/v1/maintenance/due`` to whoever may maintain each table, and the work runs on the caller's compute and
commits through ``version/create``, which judges each commit. A scheduled job doing that is bring-your-own and lives
outside this repository (``docs/MAINTENANCE-JOBS.md``). This script is the same caller run by a person, for a
development estate that has no such job: it reads the list as the bearer it is given and runs each table's ``jobs`` in
their order, Lance's own operations with the job's options, on a dataset it opens through the namespace:

- ``optimize_indices``: ``dataset.optimize.optimize_indices(**options)``, a ``CreateIndex`` commit;
- ``compact``: Lance's compaction protocol (``Compaction.plan``, each task, ``Compaction.commit``: a
  ``ReserveFragments`` and a ``Rewrite``). Stable row ids survive it (``lance_docs/lance/format/table/row_id_lineage.md``),
  so a reader's cursor on a table's ``_rowid`` does not move.

Why a person would run it: every commit to a table adds a fragment, and each ``_rowid``-filtered read of one costs per
fragment. Measured on the dev estate 2026-11-13, a table at 935 fragments answered such a read in 213 ms against 12 ms
at 2.

A table whose job fails stops there, since a later job assumes the earlier one ran; the next table goes on. Version
expiry is maintenance's, which the catalog's announcement of each commit sets off.

Usage::

    uv run python scripts/maintain_due_tables.py --token-file <a file holding the person's OIDC id_token>
    uv run python scripts/maintain_due_tables.py --catalog-url http://localhost:8080/api/catalog --only 'acme$raw'

The bearer is read from a file, never from the environment or an argument: either is readable by every process of the
same user. With no ``--token-file`` the run sends no bearer, for an auth-off local stack.

Env (argparse overrides it)::

    MAINTAIN_CATALOG_URL    the catalog's public base (default http://localhost:8080/api/catalog)
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Annotated, Final, Literal

import httpx
import lance
import lance_namespace
from lance.optimize import Compaction, CompactionOptions
from pydantic import BaseModel, ConfigDict, Field


#: The Lance Namespace spec's identifier delimiter, which the due list joins a table's name with.
_DELIMITER: Final = "$"
#: The due list's page size: the door's own ceiling is 1000.
_PAGE: Final = 100
#: How long one catalog request of the due list may take.
_TIMEOUT_SECONDS: Final = 60.0


class CompactJob(BaseModel):
    """A ``compact`` job: its options are Lance's ``CompactionOptions`` names."""

    model_config = ConfigDict(extra="forbid")

    table: str
    operation: Literal["compact"]
    options: CompactionOptions = Field(default_factory=lambda: CompactionOptions())


class OptimizeIndicesOptions(BaseModel):
    """An ``optimize_indices`` job's options, ``optimize_indices``' own keywords."""

    model_config = ConfigDict(extra="forbid")

    index_names: list[str] | None = None
    num_indices_to_merge: int | None = None
    retrain: bool | None = None


class OptimizeIndicesJob(BaseModel):
    """An ``optimize_indices`` job."""

    model_config = ConfigDict(extra="forbid")

    table: str
    operation: Literal["optimize_indices"]
    options: OptimizeIndicesOptions = Field(default_factory=OptimizeIndicesOptions)


type Job = Annotated[CompactJob | OptimizeIndicesJob, Field(discriminator="operation")]


class DueTable(BaseModel):
    """One entry of the due list, as far as this script needs it."""

    model_config = ConfigDict(extra="ignore")

    table: str
    jobs: list[Job] = Field(default_factory=list)


class DuePage(BaseModel):
    """One page of the due list."""

    model_config = ConfigDict(extra="ignore")

    tables: list[DueTable] = Field(default_factory=list)
    page_token: str | None = None


def due_tables(client: httpx.Client) -> list[DueTable]:
    """Every table the due list names to this caller, page by page."""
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
    """Run one job on its table, opened through ``namespace``, so every commit goes through ``version/create``."""
    dataset = lance.dataset(namespace_client=namespace, table_id=job.table.split(_DELIMITER))
    match job:
        case CompactJob():
            plan = Compaction.plan(dataset, job.options)
            if plan.tasks:
                Compaction.commit(dataset, [task.execute(dataset) for task in plan.tasks])
        case OptimizeIndicesJob():
            dataset.optimize.optimize_indices(**job.options.model_dump(exclude_none=True))


def fragments(namespace: lance_namespace.LanceNamespace, table: str) -> int:
    """The fragment count of ``table`` as it now stands."""
    return len(lance.dataset(namespace_client=namespace, table_id=table.split(_DELIMITER)).get_fragments())


def main() -> int:
    """One run: each due table's jobs, in order; non-zero when any failed or the list could not be read."""
    parser = argparse.ArgumentParser(description="Run each table's due maintenance jobs through the catalog's doors.")
    parser.add_argument("--catalog-url", default=os.environ.get("MAINTAIN_CATALOG_URL", "http://localhost:8080/api/catalog"))
    parser.add_argument("--token-file", type=Path, help="a file holding the caller's OIDC bearer (none = auth off)")
    parser.add_argument(
        "--only",
        default="",
        help="maintain only the tables under this warehouse or namespace, named in full from the warehouse, e.g. 'lance_catalog$provenance'",
    )
    args = parser.parse_args()
    token = args.token_file.read_text(encoding="utf-8").strip() if args.token_file is not None else ""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    catalog_url = args.catalog_url.rstrip("/")

    with httpx.Client(base_url=catalog_url, headers=headers, timeout=_TIMEOUT_SECONDS) as client:
        listed = due_tables(client)
    chosen = [due for due in listed if due.jobs and (not args.only or due.table.startswith(f"{args.only}{_DELIMITER}"))]
    print(f"due list: {len(listed)} tables, {len(chosen)} to maintain")
    namespace = lance_namespace.connect("rest", {"uri": catalog_url, **{f"headers.{name}": value for name, value in headers.items()}})
    failed = 0
    for due in chosen:
        before = fragments(namespace, due.table)
        for job in due.jobs:
            try:
                run_job(namespace, job)
            # Any exception: one table's refusal or outage must not stop the rest of the run, which reports it.
            except Exception as exc:  # noqa: BLE001 — one table's failure is printed with its type, and the run exits 1
                failed += 1
                print(f"  FAILED    {due.table} {job.operation}: {type(exc).__name__}: {str(exc)[:300]}")
                break
            print(f"  ran       {due.table} {job.operation} {job.model_dump(exclude_none=True)['options']}")
        print(f"  {due.table}: {before} -> {fragments(namespace, due.table)} fragments")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
