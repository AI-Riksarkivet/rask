"""Judges the tables derived from an erased one, which may hold the subject's rows too (ADR 0178, ADR 0183).

A table is derived when a commit to it declared the erased table, or a table derived from that one, as an input. The
erased table's predicate cannot judge it, since it may keep the subject under other columns. So an obligation stays open
until each derived table is settled. A derived table is:

- `followed`: an obligation recorded on it follows this one. Settled.
- `failed`: it exists, live or in the trash, and no obligation follows on it.
- `held`: no obligation can be recorded on it, and its bytes are still there. Either it was deregistered, or it was
  dropped with its bytes and the purge has not deleted them yet.
- `gone`: no obligation can be recorded on it, and nothing is left at its last location, or another table's row holds
  that location. Settled.

An input counts from the moment it is declared, even where the commit then failed: naming a table too many is safe. A
write that declared no inputs is not reached, and neither is a deregistered table that was registered again, which has a
new uuid.

Every function blocks, so call it from a worker thread.
"""

from datetime import datetime
from functools import partial
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import Settings
from catalog.services import erasure_obligations, provenance
from catalog.services.erasure import OPEN_OUTCOMES, SurfaceResult, derived_key, derived_surface
from catalog.services.erasure_obligations import ErasureObligation
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import key_uri, store_of
from lakehouse.records import table_rows, trash
from lakehouse.storage import objectfs
from lakehouse.storage.options import StorageOptions
from lakehouse.table_paths import store_place


_FOLLOWED: Final = "an erasure obligation recorded on it follows this one, and judges it with a predicate of its own"
_DEREGISTERED: Final = (
    "deregistered, its bytes left at its location outside the catalog, where they may hold the subject: the obligation is held until they are deleted"
)
_AWAITING_PURGE: Final = (
    "dropped with its bytes, which wait at its location for the purge to delete and may hold the subject until then: the obligation is held until "
    "they are deleted"
)
_DROPPED: Final = "it was dropped with its bytes, so nothing of it can hold the subject or an obligation"
_RELOCATED: Final = "another table took its location since, and may hold its bytes under a uuid no link names"


def judge(settings: Settings, database: Database, so: StorageOptions, *, obligation: ErasureObligation) -> list[SurfaceResult]:
    """Judge every table derived from the obligation's table, nearest first.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
        InternalError: The catalog's database refused a statement.
        OSError: A derived table's location could not be read.
    """
    derivation = database.read_blocking(partial(_Derivation.read, obligation=obligation))
    return _judged_walk(so, derivation, store=store_of(settings.root), obligation=obligation)


class LateDerived(BaseModel):
    """The derived tables newly found for an obligation that was already released."""

    obligation_id: str
    tables: list[str]


def watch_released(settings: Settings, database: Database, so: StorageOptions) -> list[LateDerived]:
    """Find derived tables that released obligations missed, list them on the obligation, and return the new ones.

    A table is missed when the transaction that declared it was still open while the verification read. A release is
    final, so the table is listed for somebody to erase it. A table first declared after the release is not listed: it
    read data the erasure had already cleaned.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
        InternalError: The catalog's database refused a statement.
        OSError: A derived table's location could not be read.
    """
    found: list[LateDerived] = []
    for obligation, derivation in database.read_blocking(_released_walks):
        late = _late(so, derivation, store=store_of(settings.root), obligation=obligation)
        if late and (added := database.write_blocking(partial(erasure_obligations.list_late_derived, obligation_id=obligation.obligation_id, late=late))):
            found.append(LateDerived(obligation_id=obligation.obligation_id, tables=added))
    return found


async def _released_walks(session: AsyncSession) -> list[tuple[ErasureObligation, _Derivation]]:
    return [(obligation, await _Derivation.read(session, obligation=obligation)) for obligation in await erasure_obligations.released(session)]


def _late(so: StorageOptions, derivation: _Derivation, *, store: str, obligation: ErasureObligation) -> list[str]:
    released_at = obligation.released_at
    if released_at is None:
        return []
    owed = {
        key
        for surface in _judged_walk(so, derivation, store=store, obligation=obligation)
        if surface.outcome in OPEN_OUTCOMES and (key := derived_key(surface.surface)) is not None
    } - set(obligation.late_derived)
    # A table with no recorded time is listed, since nothing shows that it came after the release.
    return sorted(key for key in owed if (at := derivation.first_declared.get(key)) is None or at < released_at)


def _judged_walk(so: StorageOptions, derivation: _Derivation, *, store: str, obligation: ErasureObligation) -> list[SurfaceResult]:
    ordered = sorted(derivation.depths, key=lambda key: (derivation.depths[key], key))
    if not ordered:
        return []
    followed = derivation.followed
    unfollowed = [key for key in ordered if key not in followed]
    left = derivation.last_seen_at
    kept = frozenset(
        key
        for key in unfollowed
        if key in left and key not in derivation.relocated and objectfs.is_lance_dataset_root(store_place(key_uri(store, left[key])), so)
    )
    standing = _Standing(
        followed=frozenset(followed), awaiting_purge=derivation.awaiting_purge, held=derivation.held, kept=kept, relocated=derivation.relocated
    )
    return [_judged(key, derivation.names.get(key, key), standing, obligation_id=obligation.obligation_id) for key in ordered]


class _Standing(BaseModel):
    """The state of the derived tables, as sets of their uuids."""

    model_config = ConfigDict(frozen=True)

    #: Tables with an obligation that follows the source's.
    followed: frozenset[str]
    #: Tables dropped with their bytes, which the purge has not deleted yet.
    awaiting_purge: frozenset[str]
    #: Tables that have a row.
    held: frozenset[str]
    #: Tables with no row whose last location still holds a dataset.
    kept: frozenset[str]
    #: Tables with no row whose last location belongs to another table now.
    relocated: frozenset[str]


class _Derivation(BaseModel):
    """The tables derived from one table, keyed by their uuids."""

    model_config = ConfigDict(frozen=True)

    #: The number of steps from the source, 1 for a table written from it.
    depths: dict[str, int]
    #: The last recorded name of each table.
    names: dict[str, str]
    #: When each table was first declared to read the source or a table derived from it.
    first_declared: dict[str, datetime]
    #: Tables dropped with their bytes, which the purge has not deleted yet.
    awaiting_purge: frozenset[str]
    #: Tables that have a row, live or in the trash.
    held: frozenset[str]
    #: The last known path of each table that has no row, decoded as a store key is.
    last_seen_at: dict[str, str]
    #: Tables with no row whose last location belongs to another table now.
    relocated: frozenset[str]
    #: Tables with an obligation that follows the source's.
    followed: frozenset[str]

    @classmethod
    async def read(cls, session: AsyncSession, *, obligation: ErasureObligation) -> _Derivation:
        source = UUID(obligation.table_uuid)
        walked = await provenance.derived_to_the_last(session, source)
        tables = [table.uuid for table in walked]
        seen = await provenance.seen(session, tables)
        first = await provenance.first_declared(session, tables, inputs=[source, *tables])
        rows = await table_rows.of_uuids(session, [str(table) for table in tables])
        last_seen_at = {str(uuid): table.location for uuid, table in seen.items() if table.location and str(uuid) not in rows}
        holding = await table_rows.at_keys(session, set(last_seen_at.values()))
        relocated = {key for key, path in last_seen_at.items() if path in holding}
        return cls(
            depths={str(table.uuid): table.depth for table in walked},
            names={str(uuid): table.name for uuid, table in seen.items()},
            first_declared={str(uuid): at for uuid, at in first.items()},
            awaiting_purge=frozenset(await trash.awaiting_purge_among(session, [str(table) for table in tables])),
            held=frozenset(rows),
            last_seen_at=last_seen_at,
            relocated=frozenset(relocated),
            # Read last: an obligation is never deleted, so one recorded meanwhile can only be missed, never miscounted.
            followed=frozenset(await erasure_obligations.followed_tables(session, obligation.obligation_id)),
        )


def _judged(key: str, name: str, standing: _Standing, *, obligation_id: str) -> SurfaceResult:
    """Judge one derived table. The detail names it, so `catalog.services.erasure.shown` must filter it for a reader."""
    surface = derived_surface(key)
    if key in standing.followed:
        return SurfaceResult(surface=surface, outcome="followed", detail=f"{name}, derived from this table: {_FOLLOWED}")
    # Before `held`: a destroyed table keeps its row until the purge, and no obligation can be recorded on it.
    if key in standing.awaiting_purge:
        return SurfaceResult(surface=surface, outcome="held", detail=f"{name}, derived from this table: {_AWAITING_PURGE}")
    if key in standing.held:
        owed = (
            f"{name}, derived from this table: no erasure obligation follows this one on it: whoever may erase it records one with a "
            f"predicate of its own, naming `follows`: {obligation_id} (undropping it first while it is in the trash)"
        )
        return SurfaceResult(surface=surface, outcome="failed", detail=owed)
    if key in standing.kept:
        return SurfaceResult(surface=surface, outcome="held", detail=f"{name}, derived from this table: {_DEREGISTERED}")
    return SurfaceResult(surface=surface, outcome="gone", detail=f"{name}, derived from this table: {_RELOCATED if key in standing.relocated else _DROPPED}")
