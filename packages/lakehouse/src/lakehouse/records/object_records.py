"""The control-root records a governed object holds under its uuid, in one list (ADR 0173 §8, [[LH-523]]).

Every record rask attaches to a table or namespace on the control root is keyed ``record_key(<prefix>, kind, uuid)``,
by the uuid the catalog minted for the object, never by its name. A rename keeps the uuid, so it moves no record, and a
name another object gave up reaches none of them. A door that ends an object ends its records through
:data:`OBJECT_RECORD_PREFIXES` rather than naming the stores one by one, so none ends some and forgets the rest; a
record an ending missed governs nothing, since no other object holds its uuid.

Not listed, each for its own reason:

- Grants live in OpenFGA; the catalog's ``authz.object_grants`` revokes them.
- Everything else an object holds is a row of the catalog's database (ADR 0230): its trash, protection and location
  (``rask.governed_objects``), its contract and policy, its data directories and base record, which the catalog's
  ``services.object_endings`` ends with these, under the same uuid; its due row and cadence stamps, and a table's commit
  authors, filings, marks, committed files and history holds, go by their foreign key's cascade. A clone's ending
  (:mod:`catalog.services.clone_ending_records`) is filed BY the ending of the object, to outlive it until the clone's
  holds are released, and an erasure obligation stays as the record of a request.

Every function is BLOCKING IO; callers threadpool it.
"""

from typing import Final

from lakehouse.records import commit_turns
from lakehouse.records.record_store import delete_record, record_key
from lakehouse.storage.options import StorageOptions


__all__ = [
    "OBJECT_RECORD_PREFIXES",
    "end_object_records",
]


#: Every control-root registry holding one record per object under its uuid.
OBJECT_RECORD_PREFIXES: Final = (commit_turns.PREFIX,)


def end_object_records(control_root: str, storage_options: StorageOptions, kind: str, *, uuid: str) -> list[str]:
    """Delete every record the object ``uuid`` names holds, and return the prefixes of the records that existed."""
    ended: list[str] = []
    for prefix in OBJECT_RECORD_PREFIXES:
        if delete_record(control_root, storage_options, record_key(prefix, kind, uuid)):
            ended.append(prefix)
    return ended
