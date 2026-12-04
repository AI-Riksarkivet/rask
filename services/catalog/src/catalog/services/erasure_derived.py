"""The tables derived from an erased one, each holding the obligation until an obligation of its own follows it ([[LH-332]]).

An erasure covers one table. A run that read it wrote rows into another table, which keeps them whatever the job does to
this one, and the source's predicate cannot judge that table: it may keep the subject under columns of its own, or only
as a column holding the source's stable row ids (`lance_docs/lance/format/table/row_id_lineage.md` "Stable Row ID").
So the verification names every table derived from the erased one and holds the obligation open until whoever may erase
each records an obligation following it, with a predicate of its own (owner, 2026-10-20, ADR 0178).

**A TABLE IS DERIVED WHEN A COMMIT WRITING IT DECLARED THE SOURCE, OR A TABLE DERIVED FROM IT, AMONG ITS INPUTS** (ADR 0183,
ADR 0231). The catalog's provenance rows name such a table (:func:`catalog.services.provenance.derived_to_the_last`): a link
a commit confirmed, and an input a door declared just before it filed its pending commit, so a table is named the moment
its commit can land, whether the catalog lived to announce it or not. The walk goes to the last table, since a table left
unnamed is a subject forgotten.

A derived table is:

* ``followed`` while an obligation recorded on it follows this one, open or released, directly or through a chain
  (:func:`catalog.services.erasure_obligations.followed_tables`);
* ``failed`` while a location claim is held for it, live or recoverably dropped, and no obligation follows this one on
  it, which keeps the obligation open;
* ``held`` once deregistered with its bytes still at its location: the claim is released, so no obligation can be
  recorded on it, and the bytes may hold the subject, so the obligation stays open until they are deleted; and while
  a destroying drop's bytes wait for the purge, which no request deletes and no undrop restores;
* ``gone`` once no obligation can be recorded on it and nothing of it stands: its claim released and no dataset at its
  location, or no claim recording it any more, its location taken by another table since.

The claims are read whole (:func:`lakehouse.records.location_claims.every_claim`): a claim that cannot be read may be
the table's own, which would otherwise pass as gone.

A declaration is kept whether its commit landed or not, so a commit that failed after declaring names its table derived
too: a superset is the safe direction.

**WHAT THIS CANNOT PROMISE.** A write that declares no inputs derives from nothing, so a run that read this table and said
not so is not reached. A release is final: a table the walk reaches only after it, whose declaration came before it (a
declaration whose transaction was still open when the verification read), is a late derived table, which the commit
reconciler's tick lists on the obligation and pages (:func:`watch_released`). A deregistered table registered again at
its location is a table of a new uuid that no link names, and the claim it takes leaves the old uuid named by no claim,
so it reads as gone.

Every function is BLOCKING IO, run on a worker thread: the provenance rows are read on the database's own loop in one
read-only transaction (:meth:`lakehouse.database.Database.read_blocking`).
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from functools import cache, partial
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import CatalogStore, Settings
from catalog.services import erasure_obligations, provenance, table_claims
from catalog.services.erasure import OPEN_OUTCOMES, SurfaceResult, derived_key, derived_surface
from catalog.services.erasure_obligations import ErasureObligation
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import key_uri, store_of
from lakehouse.records import location_claims, trash
from lakehouse.storage import objectfs
from lakehouse.storage.options import StorageOptions


_FOLLOWED: Final = "an erasure obligation recorded on it follows this one, and judges it with a predicate of its own"
_DEREGISTERED: Final = (
    "deregistered, its bytes left at its location outside the catalog, where they may hold the subject: the obligation is held until they are deleted"
)
_AWAITING_PURGE: Final = (
    "dropped with its bytes, which wait at its location for the purge to delete and may hold the subject until then: the obligation is held until "
    "they are deleted"
)
_DROPPED: Final = "it was dropped with its bytes, so nothing of it can hold the subject or an obligation"
_RELOCATED: Final = "no claim records it any more: another table took its location since, and may hold its bytes under a uuid no link names"


def judge(settings: Settings, database: Database, so: StorageOptions, *, obligation: ErasureObligation) -> list[SurfaceResult]:
    """Every table derived from ``obligation``'s table, nearest first, as a ``derived:<uuid>`` surface each.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer the walk.
        InternalError: The catalog's database refused a statement of the walk.
        OSError: A claim or a derived table's location could not be read.
        ValueError: A claim record is malformed.

    The verification reports any of them as a failed ``derived`` surface, which keeps the obligation open.
    """
    derivation = database.read_blocking(partial(_Derivation.read, source=UUID(obligation.table_uuid)))
    obligations = erasure_obligations.list_obligations(settings.registry_root, settings.storage_options())
    return _judged_walk(settings, so, derivation, obligation=obligation, obligations=obligations, claimed=partial(_claimed, settings))


class LateDerived(BaseModel):
    """The late derived tables one tick found for one released obligation."""

    obligation_id: str
    tables: list[str]


def watch_released(settings: Settings, database: Database, so: StorageOptions) -> list[LateDerived]:
    """List on each released obligation every late derived table found since (ADR 0183 §5), and answer what was new.

    A late derived table is one derived from the obligation's table that no obligation follows the released one on and
    that still holds something of it (``failed`` or ``held``, as :func:`judge` judges it), first declared derived before
    the release. A release is final, so such a table is listed for whoever may erase it to record an obligation following
    this one; a table first declared after the release read what the erasure had already removed.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer the walk.
        InternalError: The catalog's database refused a statement of the walk.
        OSError: The obligations or a claim could not be read.
        ValueError: A claim record is malformed.
    """
    obligations = erasure_obligations.list_obligations(settings.registry_root, settings.storage_options())
    released = [o for o in obligations if o.released_at is not None]
    if not released:
        return []
    derivations = database.read_blocking(partial(_read_each, sources=[UUID(o.table_uuid) for o in released]))
    # One reading of the claims for every obligation this tick judges, and only once one needs them.
    claimed = cache(partial(_claimed, settings))
    found: list[LateDerived] = []
    for obligation, derivation in zip(released, derivations, strict=True):
        late = _late(settings, so, derivation, obligation=obligation, obligations=obligations, claimed=claimed)
        if late and (added := erasure_obligations.list_late_derived(settings.registry_root, settings.storage_options(), obligation.obligation_id, late=late)):
            found.append(LateDerived(obligation_id=obligation.obligation_id, tables=added))
    return found


async def _read_each(session: AsyncSession, *, sources: Sequence[UUID]) -> list[_Derivation]:
    """What derives from each of ``sources``, every walk in the one transaction ``session`` holds."""
    return [await _Derivation.read(session, source=source) for source in sources]


def _late(
    settings: CatalogStore,
    so: StorageOptions,
    derivation: _Derivation,
    *,
    obligation: ErasureObligation,
    obligations: Sequence[ErasureObligation],
    claimed: _Claimed,
) -> list[str]:
    released_at = obligation.released_at
    if released_at is None:
        return []
    owed = {
        key
        for surface in _judged_walk(settings, so, derivation, obligation=obligation, obligations=obligations, claimed=claimed)
        if surface.outcome in OPEN_OUTCOMES and (key := derived_key(surface.surface)) is not None
    } - set(obligation.late_derived)
    # A table the walk reached names a declaration from a table it reached; one with no time read is listed, since nothing
    # says it came after the release.
    return sorted(key for key in owed if (at := derivation.first_declared.get(key)) is None or at < released_at)


type _Claimed = Callable[[], tuple[frozenset[str], Mapping[str, str]]]


def _judged_walk(
    settings: CatalogStore,
    so: StorageOptions,
    derivation: _Derivation,
    *,
    obligation: ErasureObligation,
    obligations: Sequence[ErasureObligation],
    claimed: _Claimed,
) -> list[SurfaceResult]:
    """Each table ``derivation`` reached, judged against every obligation recorded and the claims ``claimed`` reads."""
    ordered = sorted(derivation.depths, key=lambda key: (derivation.depths[key], key))
    if not ordered:
        return []
    followed = erasure_obligations.followed_tables(obligations, obligation.obligation_id)
    unfollowed = [key for key in ordered if key not in followed]
    held, released = claimed() if unfollowed else (frozenset(), {})
    store = store_of(settings.root)
    kept = frozenset(key for key in unfollowed if key not in held and key in released and objectfs.is_lance_dataset_root(key_uri(store, released[key]), so))
    standing = _Standing(followed=frozenset(followed), awaiting_purge=derivation.awaiting_purge, held=held, kept=kept, released=frozenset(released))
    return [_judged(key, derivation.names.get(key, key), standing, obligation_id=obligation.obligation_id) for key in ordered]


class _Standing(BaseModel):
    """Where the derived tables of one walk stand, each set the uuids of the tables it names."""

    model_config = ConfigDict(frozen=True)

    #: Those an obligation following the source's is recorded on.
    followed: frozenset[str]
    #: Those a destroying drop removed whose bytes the purge has not deleted yet.
    awaiting_purge: frozenset[str]
    #: Those a location claim is held for.
    held: frozenset[str]
    #: Those deregistered with a dataset still at their released claim's location.
    kept: frozenset[str]
    #: Those a released claim records.
    released: frozenset[str]


class _Derivation(BaseModel):
    """What one reading of the provenance rows derived from one table, each derived table keyed by its uuid."""

    model_config = ConfigDict(frozen=True)

    #: Each derived table, with its links from the source: 1 for a table written from the source.
    depths: dict[str, int]
    #: The name each derived table was last recorded under.
    names: dict[str, str]
    #: When each derived table was first declared written from the source or a table the walk reached.
    first_declared: dict[str, datetime]
    #: The derived tables a destroying drop removed whose bytes the purge has not deleted yet.
    awaiting_purge: frozenset[str]

    @classmethod
    async def read(cls, session: AsyncSession, *, source: UUID) -> _Derivation:
        """Walk the provenance rows from the table ``source``, in ``session``'s transaction."""
        walked = await provenance.derived_to_the_last(session, source)
        tables = [table.uuid for table in walked]
        seen = await provenance.seen(session, tables)
        first = await provenance.first_declared(session, tables, inputs=[source, *tables])
        return cls(
            depths={str(table.uuid): table.depth for table in walked},
            names={str(uuid): table.name for uuid, table in seen.items()},
            first_declared={str(uuid): at for uuid, at in first.items()},
            awaiting_purge=frozenset(await trash.awaiting_purge_among(session, [str(table) for table in tables])),
        )


def _claimed(settings: CatalogStore) -> tuple[frozenset[str], Mapping[str, str]]:
    """The uuid of every table a location claim is held for (a live table's, and a dropped one's the trash keeps: for its
    undrop, or until the purge deletes its bytes), and the store key of every other table a released claim still records."""
    held: set[str] = set()
    released: dict[str, str] = {}
    for claim in location_claims.every_claim(table_claims.claim_store(settings)):
        if claim.uuid is None:
            continue
        if claim.released_at is None:
            held.add(claim.uuid)
        else:
            released[claim.uuid] = claim.location
    return frozenset(held), {table_uuid: location for table_uuid, location in released.items() if table_uuid not in held}


def _judged(key: str, name: str, standing: _Standing, *, obligation_id: str) -> SurfaceResult:
    """One derived table's surface; its detail names it as provenance last recorded it, which reaches only a reader who may
    see the table (:func:`catalog.services.erasure.shown`)."""
    surface = derived_surface(key)
    if key in standing.followed:
        return SurfaceResult(surface=surface, outcome="followed", detail=f"{name}, derived from this table: {_FOLLOWED}")
    # Before the held claims: a destroyed table keeps its claim until the purge, and no obligation can be recorded on it.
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
    return SurfaceResult(surface=surface, outcome="gone", detail=f"{name}, derived from this table: {_DROPPED if key in standing.released else _RELOCATED}")
