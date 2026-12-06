"""A create landing on an occupied location answers 409 with the location, not 500 with nothing.

[[LH-164]]. Measured on the live catalog 2026-09-21: `POST /v1/table/silver$features/create` answered
**500 `InternalError`, `detail: "Internal Server Error"`**, because `lance.write_dataset` raised
`OSError: Dataset already exists: s3://bind86-wh/medallion/silver` and nothing translated it. The
caller was told nothing at all; the reason existed only in the pod's traceback.

THE SPEC ALREADY SAYS 409. `lance_docs/ns_catalog/spec.yaml:1461` declares `ConflictErrorResponse` on
`CreateTable`, beside 400/401/403/404/503 — so a collision is a modelled outcome of this operation,
not an internal failure. `TableAlreadyExistsError` is the typed error `install_problem_handlers`
translates to it (both AlreadyExists shapes map to 409, spec code 2).

IT IS NOT THE SAME 409 AS A DUPLICATE TABLE, and the detail must not pretend it is. The catalog holds
no record here — the bytes are ungoverned residue at the location the catalog COMPOSES for this id —
so "table already exists" would send the caller looking for a table that does not exist. The location
is the actionable fact, and it is the one thing the 500 withheld.

THE SIBLING TRANSLATION IN THE SAME `except OSError` IS THE MODEL: it matches lance's specific phrase
rather than a broad word, so a genuine infra OSError still surfaces as a 500 rather than being
mislabelled a client error.

NAMING THE LOCATION IS NOT A DISCLOSURE, and it is worth writing down because it looks like one.
`fastapi/exception-handlers.md` says a response body never carries file paths, and the location that
surfaced here was in ANOTHER warehouse's bucket than the caller named. It is still safe: the spec's
own `CreateTableResponse` carries `location` as a plain field, so a SUCCESSFUL create on this exact
call returns the same string. A 409 that withheld it would tell the caller less than the 200 would,
for a request they are already authorized to make. The rule bites on paths the API does not publish —
tracebacks, server filesystem, driver internals — not on a resource location the contract names.
"""

from pathlib import Path

import lance
import pyarrow as pa
import pytest
from lance_namespace import TableAlreadyExistsError

from catalog.services.tables import creation
from lakehouse.storage.options import StorageOptions


def _arrow_table() -> pa.Table:
    return pa.table({"id": pa.array([1, 2, 3], pa.int64())})


def test_a_collision_answers_conflict_and_names_the_location(tmp_path: Path) -> None:
    """A dataset pylance itself wrote at the location, so the phrase the translation matches is the installed Lance's."""
    location = str(tmp_path / "silver")
    lance.write_dataset(_arrow_table(), location)

    with pytest.raises(TableAlreadyExistsError) as caught:
        creation._write_blob(_arrow_table(), location, StorageOptions(), mode="create", external_blob_bases=[])

    assert location in str(caught.value), f"the conflict does not name the location it collided on: {caught.value!s}"


def test_an_unrelated_os_error_is_still_a_500(tmp_path: Path) -> None:
    """A translation that swallows every OSError turns real infra failures into client errors — the reason the sibling
    leg in this handler matches a phrase rather than a word. A location beneath a regular file fails Lance's walk with
    "Not a directory" (measured on pylance 15.0.0)."""
    (tmp_path / "a-file").write_text("not a directory")

    with pytest.raises(OSError, match="Not a directory") as caught:
        creation._write_blob(_arrow_table(), str(tmp_path / "a-file" / "silver"), StorageOptions(), mode="create", external_blob_bases=[])

    assert not isinstance(caught.value, TableAlreadyExistsError), "an infra OSError was mislabelled a conflict"
