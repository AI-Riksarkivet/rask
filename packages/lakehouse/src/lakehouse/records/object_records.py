"""The control-root records a governed object holds under its uuid, in one list (ADR 0173 §8, [[LH-523]]).

Every record rask attaches to a table or namespace on the control root is keyed ``record_key(<prefix>, kind, uuid)``,
by the uuid the catalog minted for the object, never by its name. A rename keeps the uuid, so it moves no record, and a
name another object gave up reaches none of them. A door that ends an object ends its records through
:data:`OBJECT_RECORD_PREFIXES` rather than naming the stores one by one, so none ends some and forgets the rest; a
record an ending missed governs nothing, since no other object holds its uuid.

Not listed, each for its own reason:

- The trash record (:mod:`lakehouse.records.trash`) is the record of an object that is not live, and a drop files it
  rather than ending it.
- Grants live in OpenFGA; the catalog's ``authz.object_grants`` revokes them.
- A table's data contract and a table's or namespace's maintenance policy are rows of the catalog's database (ADR 0230),
  which the catalog's ``services.object_endings`` ends with these, under the same uuid.
- Location claims and base records are keyed by the table's location, and the claim records the uuid.
- A clone's ending (:mod:`catalog.services.clone_ending_records`) is keyed by its location too, and is filed BY the ending of the
  object, to outlive it until the clone's holds are released: ending it here would end it before its work is done.
- A due record and an erasure obligation each end on their own terms: the sweep clears a due record no table holds,
  and an obligation stays as the record of a request.

Every function is BLOCKING IO; callers threadpool it.
"""

from typing import Final

from lakehouse.records import branch_trash, commit_records, commit_turns, control_prefixes, file_identities, history_fences, maintenance_policies, protection
from lakehouse.records.record_store import delete_record, record_key
from lakehouse.storage.options import StorageOptions


__all__ = [
    "OBJECT_RECORD_PREFIXES",
    "end_object_records",
]


#: Every control-root registry holding one record per object under its uuid.
OBJECT_RECORD_PREFIXES: Final = (
    protection.PREFIX,
    history_fences.PREFIX,
    commit_turns.PREFIX,
    commit_records.MARKS_PREFIX,
    control_prefixes.LABELS,
)


def end_object_records(control_root: str, storage_options: StorageOptions, kind: str, *, uuid: str) -> list[str]:
    """Delete every record the object ``uuid`` names holds, and return the prefixes of the records that existed.

    A table also holds one record per stock commit whose author the catalog recorded (:mod:`commit_records`), one per
    commit that added a file (:mod:`file_identities`), maintenance's stamps (:func:`maintenance_policies.end_table_state`)
    and one per branch a recoverable delete hid (:mod:`branch_trash`), each under a directory of its uuid, which go with
    the rest.
    """
    ended: list[str] = []
    for prefix in OBJECT_RECORD_PREFIXES:
        if delete_record(control_root, storage_options, record_key(prefix, kind, uuid)):
            ended.append(prefix)
    if kind == "table" and commit_records.end_authors(control_root, storage_options, uuid):
        ended.append(commit_records.AUTHORS_PREFIX)
    if kind == "table" and file_identities.end(control_root, storage_options, uuid):
        ended.append(file_identities.PREFIX)
    if kind == "table" and maintenance_policies.end_table_state(control_root, storage_options, uuid):
        ended.append(maintenance_policies.STATE_PREFIX)
    if kind == "table" and branch_trash.end_table(control_root, storage_options, uuid):
        ended.append(branch_trash.PREFIX)
    return ended
