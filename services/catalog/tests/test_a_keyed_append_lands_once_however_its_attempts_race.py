"""An append under an `Idempotency-Key` lands once, however its attempts race ([[LH-576]]).

An attempt whose answer was lost may still be committing when a resend takes its key over. Each attempt records the
version it plans before it commits, and the takeover looks for a commit carrying the key at the versions recorded, so a
commit the stalled attempt lands between that look and the takeover's own commit takes the version the takeover
planned: the takeover's commit loses, it looks again, finds the stalled attempt's version recorded and its commit
carrying the key, and answers with it.

The stalled attempt is run inside the takeover's first look, after that look has opened its version, so the
interleaving happens on every run; the table, its versions and both commits are real pylance. A planned version whose
transaction cannot be read, whatever pylance raises for it, leaves the outcome untold, and nothing is appended.
"""

from pathlib import Path

import lance
import pyarrow as pa
import pytest
from lance_namespace import ConcurrentModificationError, CreateNamespaceRequest, InsertIntoTableRequest, LanceNamespace, connect
from tables_by_name import open_by_name

from catalog.core.run_context import IDEMPOTENCY_KEY_PROPERTY, OPERATION_PROPERTY
from catalog.services.tables import commits
from catalog.services.tables.commits import CommittedUnderKey, KeyFence
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import insert_into_table
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged


TABLE_ID = ["wh", "keyed"]
MARK = "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f60"


def _body(*ids: int) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(list(ids), pa.int64())}))


class _Keyed:
    """A one-row table, and an append of one row to it under the key :data:`MARK`, fenced by the versions planned."""

    def __init__(self, tmp_path: Path, catalog_pool: Database) -> None:
        root = str(tmp_path / "data")
        control = ControlRoot(control_root=str(tmp_path / "control"), storage_options={})
        self.namespace: LanceNamespace = connect("dir", {"root": root})
        self.namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
        create_table(
            self.namespace,
            StorageOptions(),
            TABLE_ID,
            table=pa.table({"id": pa.array([1], pa.int64())}),
            root=root,
            mode="create",
            control=control,
            claims=judged(control, catalog_pool),
            holder="$".join(TABLE_ID),
        )
        self._table = door_table(self.namespace, control, TABLE_ID, database=catalog_pool)
        self.opened = self.landed().version
        # The key's row: the versions its attempts planned, each recorded before its commit and all answered to every attempt.
        self._planned: set[int] = set()

    def _plan(self, version: int) -> frozenset[int]:
        self._planned.add(version)
        return frozenset(self._planned)

    def insert(self) -> object:
        return insert_into_table(
            self._table,
            StorageOptions(),
            InsertIntoTableRequest(id=TABLE_ID, mode="append"),
            data=_body(2),
            max_bytes=1 << 20,
            transaction_properties={OPERATION_PROPERTY: "insert", IDEMPOTENCY_KEY_PROPERTY: MARK},
            fence=KeyFence(mark=MARK, plan=self._plan),
        )

    def landed(self) -> lance.LanceDataset:
        return open_by_name(self.namespace, StorageOptions(), TABLE_ID)


def test_a_takeover_racing_its_stalled_original_finds_its_commit_and_appends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_pool: Database
) -> None:
    keyed = _Keyed(tmp_path, catalog_pool)
    look = commits._Fenced.refuse_landed
    stalled: list[str] = []

    def the_original_lands_during_the_takeovers_look(fenced: commits._Fenced, dataset: lance.LanceDataset) -> None:
        if not stalled:
            stalled.append("committing")
            keyed.insert()
        look(fenced, dataset)

    monkeypatch.setattr(commits._Fenced, "refuse_landed", the_original_lands_during_the_takeovers_look)

    with pytest.raises(CommittedUnderKey) as found:
        keyed.insert()

    assert (found.value.version, found.value.answer) == (keyed.opened + 1, {"num_inserted_rows": 1})
    landed = keyed.landed()
    assert (landed.version, sorted(landed.to_table()["id"].to_pylist())) == (keyed.opened + 1, [1, 2]), "the takeover appended its rows again"


def test_a_planned_version_whose_transaction_cannot_be_converted_is_refused_and_appends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_pool: Database
) -> None:
    keyed = _Keyed(tmp_path, catalog_pool)
    keyed.insert()

    def unconvertible(_dataset: lance.LanceDataset, _version: int) -> None:
        raise ValueError("an operation this binding cannot convert")

    monkeypatch.setattr(lance.LanceDataset, "read_transaction", unconvertible)

    with pytest.raises(ConcurrentModificationError, match="cannot be told"):
        keyed.insert()

    landed = keyed.landed()
    assert (landed.version, sorted(landed.to_table()["id"].to_pylist())) == (keyed.opened + 1, [1, 2]), "an untold outcome must append nothing"
