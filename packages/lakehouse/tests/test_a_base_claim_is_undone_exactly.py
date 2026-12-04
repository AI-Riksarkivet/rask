"""A table's base record is rows of the catalog's database, and a write's claim on it is undone exactly (ADR 0230 §1).

A create or register claims its bases before its write lands, and a write that never lands releases its claim: the record
it created goes whole, or, where the record stood already (a register at a location a declaration left, a clone
registered again), only the entries the claim added or re-pinned go, and the entries the record held before stay.
"""

from lakehouse.database import Database
from lakehouse.records.base_registry import BaseOrigin, BaseRole, RecordedBase, claim_bases, read_base_record, release_claim


_LOCATION = "s3://wh/ns/t"
_DATA = RecordedBase(path="s3://second-store/data", role=BaseRole.DATA, origin=BaseOrigin.CREATE)
_BLOBS = RecordedBase(path="s3://media/blobs", role=BaseRole.EXTERNAL_BLOB, origin=BaseOrigin.REGISTER)


def _source(version: int) -> RecordedBase:
    source = "s3://wh/ns/source"
    return RecordedBase(path=source, role=BaseRole.DERIVED_FROM, is_dataset_root=True, origin=BaseOrigin.REGISTER, source_table=source, version=version)


def _held(database: Database) -> dict[tuple[str, str, bool, BaseRole], int | None] | None:
    record = read_base_record(database, _LOCATION)
    return None if record is None else {entry.identity: entry.version for entry in record.entries}


def test_a_claim_changes_only_what_it_lacked_and_its_release_undoes_only_that(catalog_pool: Database) -> None:
    first = claim_bases(catalog_pool, _LOCATION, [_DATA, _source(3)])
    restated = claim_bases(catalog_pool, f"{_LOCATION}/", [_DATA, _source(3)])
    widened = claim_bases(catalog_pool, _LOCATION, [_DATA, _BLOBS, _source(5)])
    after_the_claims = _held(catalog_pool)

    release_claim(catalog_pool, widened)
    after_the_widening_is_undone = _held(catalog_pool)
    release_claim(catalog_pool, first)

    assert (first.created, restated.created, restated.added, widened.created) == (True, False, [], False)
    assert {entry.identity for entry in widened.added} == {_BLOBS.identity, _source(5).identity}
    assert after_the_claims == {_DATA.identity: None, _BLOBS.identity: None, _source(5).identity: 5}
    assert after_the_widening_is_undone == {_DATA.identity: None}
    assert _held(catalog_pool) is None
