---
title: Use rask from Python
---

# Use rask from Python

rask has no client library. It serves the [Lance Namespace](https://lance.org/format/namespace/) API, so `pylance` and
`lancedb` talk to it as published. This page holds the parts neither library's own documentation covers. Its code runs
in rask's test suite against a real catalog, top to bottom, with pylance 15.0.0 and lancedb 0.42.1.

You need the catalog's address (`https://<host>/api/catalog`), a file holding an access token the catalog accepts, and a
warehouse in which you may create a namespace.

## Connect, and stay signed in

A token expires, and a job may outlive it. Give the client a *context provider* instead of a token: pylance asks it for
headers before every request to the catalog. In Kubernetes the token file is a projected ServiceAccount token, which the
kubelet replaces before it expires; elsewhere, have your sign-in helper rewrite the file.

```python
import os
from pathlib import Path

from lance.namespace import DynamicContextProvider, RestNamespace

CATALOG_URL = os.environ["RASK_CATALOG_URL"]
TOKEN_FILE = Path(os.environ["RASK_TOKEN_FILE"])
WAREHOUSE = os.environ["RASK_WAREHOUSE"]


class TokenFromFile(DynamicContextProvider):
    def provide_context(self, info: dict[str, str]) -> dict[str, str]:
        return {"headers.Authorization": f"Bearer {TOKEN_FILE.read_text().strip()}"}


catalog = RestNamespace(uri=CATALOG_URL, context_provider=TokenFromFile())
```

For a script shorter than its token, `lance_namespace.connect("rest", {"uri": CATALOG_URL, "headers.Authorization":
f"Bearer {token}"})` is enough. That client sends the same token until it is refused with `UnauthenticatedError`.

## Create, write and read a table

Every name starts with its warehouse. Name both creation options: the catalog refuses a table without them, and neither
can be changed later. An append names neither.

```python
import lance
import pyarrow as pa
from lance_namespace import CreateNamespaceRequest

ORDERS = [WAREHOUSE, "sales", "orders"]

catalog.create_namespace(CreateNamespaceRequest(id=[WAREHOUSE, "sales"]))
created = lance.write_dataset(
    pa.table({"id": [1, 2], "amount": [10, 20]}),
    namespace_client=catalog,
    table_id=ORDERS,
    mode="create",
    data_storage_version="2.2",
    enable_stable_row_ids=True,
)

orders = lance.dataset(namespace_client=catalog, table_id=ORDERS)
rows = orders.to_table()
```

For `lancedb`, hand it the same client. `lancedb.connect_namespace("rest", {...})` works too, but it keeps the token it
was given: it ignores a context provider named in its properties.

```python
from lancedb.namespace import LanceNamespaceDBConnection

database = LanceNamespaceDBConnection(catalog)
amounts = database.open_table("orders", namespace_path=[WAREHOUSE, "sales"]).to_arrow()
```

## Name the run and its inputs

A write that names its run, and the tables it read at the versions it read them, is what lineage is made of. A
namespace may require it. Send both as transaction properties when your process writes the files:

```python
import json
import uuid

TOTALS = [WAREHOUSE, "sales", "totals"]

run = {
    "rask.run_id": str(uuid.uuid4()),
    "rask.job_namespace": "sales-pipeline",
    "rask.job": "daily-totals",
    "rask.inputs": json.dumps([{"table": ORDERS, "version": orders.version}]),
}
totals = lance.write_dataset(
    pa.table({"day": [1], "total": [30]}),
    namespace_client=catalog,
    table_id=TOTALS,
    mode="create",
    data_storage_version="2.2",
    enable_stable_row_ids=True,
    transaction_properties=run,
)
```

A run id is a UUID, and an input must be a table you may read. pylance's `update`, `delete`, `add_columns` and
`merge_insert` take no transaction properties. For a row write that must name its run, use the catalog's own doors, which
take the same facts as `x-rask-*` headers. In a request's `context` a header is spelled `header.<name>`; a context
provider spells it `headers.<name>`.

```python
from lance_namespace import InsertIntoTableRequest

batch = pa.table({"day": [2], "total": [45]})
sink = pa.BufferOutputStream()
with pa.ipc.new_stream(sink, batch.schema) as writer:
    writer.write_table(batch)
body = sink.getvalue().to_pybytes()

request = InsertIntoTableRequest(
    id=TOTALS,
    mode="append",
    context={
        "header.x-rask-run-id": str(uuid.uuid4()),
        "header.x-rask-job-namespace": "sales-pipeline",
        "header.x-rask-job": "daily-totals",
        "header.x-rask-inputs": json.dumps([{"table": ORDERS, "version": orders.version}]),
        "header.Idempotency-Key": str(uuid.uuid4()),
    },
)
inserted = catalog.insert_into_table(request, body)
```

## When you do not know whether a write landed

**At a catalog door**, send the same request again with the same `Idempotency-Key`. For a day, a request the catalog
already applied is answered with the first answer and applies nothing. The body and the `x-rask-*` headers must be the
same too. The doors that take the key are the ones [the OpenAPI document](../catalog-openapi.json)
lists that header on, the four row writes among them.

```python
resent = catalog.insert_into_table(request, body)
```

**When pylance commits**, every refusal and every lost answer reads the same: an `OSError` saying the commit "may or may
not have been applied". The catalog's reason for a refusal is in the warning pylance logs just before it. A commit
carries the uuid of its transaction, so keep the transaction and look for that uuid in the table's versions:

```python
from dataclasses import replace


def landed_as(transaction: lance.Transaction, table_id: list[str]) -> int | None:
    """The version `transaction` was committed as, or None."""
    table = lance.dataset(namespace_client=catalog, table_id=table_id)
    for version in range(table.version, transaction.read_version, -1):
        found = table.read_transaction(version)
        if found is not None and found.uuid == transaction.uuid:
            return version
    return None


def commit_once(transaction: lance.Transaction, table_id: list[str]) -> int:
    """Commit `transaction` and return its version, also when an earlier attempt already committed it."""
    table = lance.dataset(namespace_client=catalog, table_id=table_id)
    try:
        committed = lance.LanceDataset.commit(table, transaction, namespace_client=catalog, table_id=table_id, namespace_client_managed_versioning=True)
    except OSError:
        version = landed_as(transaction, table_id)
        if version is None:
            raise
        return version
    return committed.version


table = lance.dataset(namespace_client=catalog, table_id=TOTALS)
staged = lance.fragment.write_fragments(pa.table({"day": [3], "total": [12]}), table, mode="append", return_transaction=True)
staged = replace(staged, transaction_properties={**run, "rask.run_id": str(uuid.uuid4())})
version = commit_once(staged, TOTALS)
```

If `commit_once` raises, the commit was not in the table when it looked. Fix what the warning names, or call it again
with the same transaction. Do not write the rows again: a second write is a new transaction, while the catalog refuses
an append of files the table already holds, so the same transaction cannot add its rows twice.

## Write one table from several workers

Open the table in each worker, through a client the worker made itself. The storage credential the catalog hands out
lasts 15 minutes by default, and only a dataset opened through a client renews it. A dataset sent to a worker by pickle
arrives without its client, and so stops writing when the credential ends. Each worker writes its files and returns their
description as JSON, and one process commits them all as one version:

```python
def write_part(rows: pa.Table) -> list[str]:
    """Runs in a worker. Nothing it writes is in the table until the commit."""
    client = RestNamespace(uri=CATALOG_URL, context_provider=TokenFromFile())
    table = lance.dataset(namespace_client=client, table_id=ORDERS, storage_options={"timeout": "120s"})
    return [json.dumps(fragment.to_json()) for fragment in lance.fragment.write_fragments(rows, table, mode="append")]


parts = [pa.table({"id": [3], "amount": [30]}), pa.table({"id": [4], "amount": [40]})]
written = [fragment for part in parts for fragment in write_part(part)]  # each call in a worker of its own

orders = lance.dataset(namespace_client=catalog, table_id=ORDERS)
append = lance.LanceOperation.Append([lance.FragmentMetadata.from_json(fragment) for fragment in written])
commit_once(lance.Transaction(read_version=orders.version, operation=append), ORDERS)
```

`storage_options={"timeout": "120s"}` is for a slow link: it is the longest one request to the store may take, and a
large file is sent in large parts. The catalog's own storage options are added to yours.
