"""Whether the catalog sanctioned the bases a table's manifest declares.

Anyone holding a table's write credential can commit a base that points at another table's bytes, and Lance then reads
through it. So every door that serves a table's rows or a credential for them asks here first. A base is sanctioned when
it is the table's own location or stands in the catalog's record for that table (`lakehouse.records.base_registry`).
"""

import logging
from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING

from lance_namespace import InvalidTableStateError
from pydantic import BaseModel, ConfigDict, SkipValidation

from lakehouse.database import Database
from lakehouse.lancekit import base_refs
from lakehouse.lancekit.features import BasePathRef
from lakehouse.records import base_registry


if TYPE_CHECKING:
    from catalog.core.config import Settings


log = logging.getLogger(__name__)

#: How many refused bases a refusal names at most.
_NAMED_BASES = 10


#: Whether a warehouse holds a bucket, a deleted warehouse that kept its bytes included. Asked from the judge's own thread.
type BucketHeld = Callable[[str], bool]


class GovernedStorage(BaseModel):
    """Storage the catalog governs, which no external blob base may reach.

    Lance resolves an external blob's pointer relative to its base, so a base covering governed bytes would let a pointer
    name any of them.
    """

    #: The catalog's root and its control root.
    roots: list[str]
    #: Whether a bucket is reserved or held by a warehouse.
    governed_bucket: Callable[[str], bool]

    def covers(self, base: str) -> bool:
        """Whether `base` contains or lies in a governed root, or lies in a governed bucket."""
        if any(base_refs.location_in_store(root, base) or base_refs.location_in_store(base, root) for root in self.roots if root):
            return True
        return base_refs.store_of(base) == "s3" and self.governed_bucket(base.partition("://")[2].split("/", 1)[0])

    @classmethod
    def from_settings(cls, settings: Settings, *, held: BucketHeld) -> GovernedStorage:
        return cls(roots=[settings.root, settings.registry_root], governed_bucket=partial(_governed_bucket, settings, held))


def _governed_bucket(settings: Settings, held: BucketHeld, bucket: str) -> bool:
    return bucket in settings.reserved_bucket_set or held(bucket)


class BaseJudge(BaseModel):
    """Judges a table's declared bases against the catalog's record, and against `configured` where a table is registered."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    #: Where the catalog's base records are read.
    database: SkipValidation[Database]
    #: The external blob bases approved for the warehouse a table is being registered in. Empty at a door that reads or
    #: vends, which judges by the record alone.
    configured: list[str]
    #: Storage in which a configured base is sanctioned only by the table's record; `None` for no such check.
    governed: GovernedStorage | None = None

    def read_record(self, location: str) -> base_registry.BaseRecord | None:
        """The base record of the table at `location`, or `None` when it has none.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer. It is never answered as `None`: a clone's
                source would then lose its protection, and its bytes could be rewritten.
        """
        return base_registry.read_base_record(self.database, location)

    @classmethod
    def from_settings(cls, settings: Settings, database: Database, *, held: BucketHeld) -> BaseJudge:
        """The judge of every door that reads or vends: by the record alone."""
        return cls(
            database=database,
            # An approved external base is judged where a door admits it, which records it. One no record holds was never
            # admitted, whatever approved prefix it lies under.
            configured=[],
            governed=GovernedStorage.from_settings(settings, held=held),
        )

    def judge(self, location: str, refs: Sequence[BasePathRef]) -> list[base_registry.BaseJudgement]:
        """The standing of each of `refs`, the bases of the table at `location`.

        A configured base that covers governed storage is judged by the record alone. Otherwise a writer could add a base
        over another tenant's bytes and have the blob door serve them.
        """
        judged = base_registry.judge_bases(location, refs, configured=self.configured, load_record=partial(self.read_record, location))
        governed = self.governed
        if governed is None or not any(j.standing is base_registry.BaseStanding.CONFIGURED and governed.covers(j.ref.path) for j in judged):
            return judged
        record = self.read_record(location)
        return [
            base_registry.judge_base(location, j.ref, configured=(), record=record)
            if j.standing is base_registry.BaseStanding.CONFIGURED and governed.covers(j.ref.path)
            else j
            for j in judged
        ]


def _foreign(location: str, refs: Sequence[BasePathRef]) -> list[BasePathRef]:
    return [ref for ref in refs if not base_registry.is_own(location, ref)]


def require_sanctioned_bases(location: str, refs: Sequence[BasePathRef], *, judge: BaseJudge) -> list[base_registry.BaseJudgement]:
    """The standing of every declared base, refusing the table when one is sanctioned by nothing.

    `location` is the table's root, for a branch too. The database is read only when a base lies outside it.

    Raises:
        InvalidTableStateError: A base is sanctioned by nothing (409). It is not a 403, because the caller's grants are
            fine and the table is what needs repair.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if not _foreign(location, refs):
        return [base_registry.BaseJudgement(ref=ref, standing=base_registry.BaseStanding.OWN) for ref in refs]
    judged = judge.judge(location, refs)
    if refused := [judgement.ref.path for judgement in judged if judgement.standing is base_registry.BaseStanding.UNRECORDED]:
        log.warning("table_refused_unrecorded_bases", extra={"location": location, "bases": refused[:_NAMED_BASES]})
        raise InvalidTableStateError(
            f"the table declares base(s) {refused[:_NAMED_BASES]} that are not inside its own location "
            "and not in the catalog's record for it. A manifest's base list can be extended by any holder of the "
            "table's write credential, so the catalog serves no read or credential through a base it did not sanction. "
            "Restore the table to a version from before the base was added, or drop it."
        )
    return judged
