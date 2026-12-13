"""What holds a project's or a warehouse's row while it changes another store: a grant writing its tuple, and the attempt
running the object's delete (ADR 0230 §1, §10).

A tuple is written in OpenFGA, which no transaction of the catalog's database spans, so the row is the arbiter. A grant
reads it ``FOR SHARE`` in a transaction it keeps open until the tuple is written. A delete's mark updates the row, so it
waits for a grant already writing, and the delete then revokes that tuple with the rest; a grant reaching a row a delete
has marked is refused. A revoke needs no hold: one racing a delete removes what the delete removes anyway. The hold lasts
only as long as its session: where the grant's transaction fails after its write (its connection lost, the server's
idle-in-transaction timeout), the lock may have gone before the tuple landed. The grant then stands if the object it held
still stands, the same one, with no delete started, since the hold's transaction changed nothing; otherwise the grant
fails, and takes its tuple back where it wrote it. A tuple the store held before the grant is never taken back: it is
another grant's, and the read that judges the object may fail with the same outage that lost the hold. Residual: an
identical grant landing between this grant's read of the store and its write is taken back with it.

A delete's attempt (:class:`DeleteRun`, ``delete_runs``) is asked for, and its lease renewed, before every step that
changes another store, and handed back when the attempt fails, so a re-issue runs at once rather than after the lease.
"""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Final, Literal

from lance_namespace import ConcurrentModificationError
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.not_found import ProjectNotFoundError, WarehouseNotFoundError
from catalog.services import projects, warehouses
from catalog.services.row_locks import waiting_at_most
from lakehouse.database import Database
from lakehouse.governed import fga_reads, fga_writes


log = logging.getLogger(__name__)

type HeldKind = Literal["project", "warehouse"]


class GrantedTuple(BaseModel):
    """The tuple a grant writes while it holds its object's row, and who writes it."""

    # `arbitrary_types_allowed` for `client`: an OpenFGA client is no pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    client: SkipValidation[OpenFgaClient]
    tuple: fga_writes.ClientTuple
    actor: str

    async def held(self) -> bool:
        """Whether the store holds the tuple now.

        Raises:
            ServiceUnavailableError: OpenFGA did not answer.
        """
        found, _ = await fga_reads.read_tuples(self.client, user=self.tuple.user, relation=self.tuple.relation, obj=self.tuple.object, page_size=1)
        return bool(found)

    async def take_back(self) -> None:
        """Delete the tuple from an object the grant's hold no longer covers.

        Raises:
            ServiceUnavailableError: OpenFGA did not answer.
        """
        await fga_writes.delete_tuples(self.client, [self.tuple], actor=self.actor, origin="grant_taken_back")  # noqa: TID251


class _Registry(BaseModel):
    """The reads and writes of one kind's rows a hold or a delete's run makes."""

    model_config = ConfigDict(frozen=True)

    #: Hold the row while it stands with no delete started; when the object it holds was made, or ``None``.
    hold_while_granted: Callable[[AsyncSession, str], Awaitable[datetime | None]]
    #: When the object was made, while it stands with no delete started, or ``None``.
    standing_since: Callable[[AsyncSession, str], Awaitable[datetime | None]]
    #: Whether its row stands, a delete it names included.
    stands: Callable[[AsyncSession, str], Awaitable[bool]]
    renew_its_delete: Callable[[AsyncSession, str, str], Awaitable[bool]]
    stop_running_its_delete: Callable[[AsyncSession, str, str], Awaitable[None]]


_REGISTRIES: Final[frozendict[HeldKind, _Registry]] = frozendict(
    {
        "project": _Registry(
            hold_while_granted=projects.hold_while_granted,
            standing_since=projects.standing_since,
            stands=projects.stands,
            renew_its_delete=projects.renew_its_delete,
            stop_running_its_delete=projects.stop_running_its_delete,
        ),
        "warehouse": _Registry(
            hold_while_granted=warehouses.hold_while_granted,
            standing_since=warehouses.standing_since,
            stands=warehouses.stands,
            renew_its_delete=warehouses.renew_its_delete,
            stop_running_its_delete=warehouses.stop_running_its_delete,
        ),
    }
)


class AttemptTakenOverError(ConcurrentModificationError):
    """Another attempt runs the delete now, or ended it: this attempt changes nothing more."""


@asynccontextmanager
async def standing_while_granted(database: Database, *, kind: HeldKind, object_id: str, granted: GrantedTuple) -> AsyncGenerator[None]:
    """Hold the row of the ``kind`` ``object_id`` for the block that writes the ``granted`` tuple, while it stands and no
    delete of it has started. Where the hold's transaction fails after the block, the grant stands if the object it held
    still stands with no delete started; otherwise the failure is raised, with the tuple taken back if the store did not
    hold it before the block.

    Raises:
        ProjectNotFoundError | WarehouseNotFoundError: It does not stand; nothing was granted.
        ConcurrentModificationError: Its delete has started, or a delete held its row past the wait; nothing was granted.
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple; nothing was granted.
    """
    registry = _REGISTRIES[kind]
    since: datetime | None = None
    fresh = block_done = False
    try:
        async with database.writing() as session, waiting_at_most(session, what=f"{kind} {object_id!r}"):
            since = await _held_since(session, kind=kind, object_id=object_id)
            fresh = not await granted.held()
            yield
            block_done = True
    except BaseException as exc:
        if not block_done:
            raise
        if await _still_held(database, registry, object_id, held=since):
            if not isinstance(exc, Exception):
                raise
            log.warning("grant_hold_ended_early", extra={"kind": kind, "object": object_id, "error": str(exc)[:300]})
            return
        if fresh:
            await _taken_back(granted, kind=kind, object_id=object_id)
        raise


async def _held_since(session: AsyncSession, *, kind: HeldKind, object_id: str) -> datetime:
    """Hold the row of the ``kind`` ``object_id`` in ``session``; when the object it holds was made.

    Raises:
        ProjectNotFoundError | WarehouseNotFoundError: It does not stand.
        ConcurrentModificationError: Its delete has started.
    """
    registry = _REGISTRIES[kind]
    held = await registry.hold_while_granted(session, object_id)
    if held is not None:
        return held
    if not await registry.stands(session, object_id):
        raise (ProjectNotFoundError if kind == "project" else WarehouseNotFoundError)(f"{kind} not found: {object_id}")
    raise ConcurrentModificationError(f"{kind} {object_id!r} is being deleted; nothing was granted")


async def _still_held(database: Database, registry: _Registry, object_id: str, *, held: datetime | None) -> bool:
    """Whether the object a grant held still stands, the same one, with no delete started; ``False`` where that cannot be
    read, since a tuple no hold covered is the one a delete may have missed."""
    try:
        async with database.reading() as session:
            return await registry.standing_since(session, object_id) == held
    except Exception as exc:  # noqa: BLE001 — unread is answered as not held: the grant fails, and only a tuple it wrote goes
        log.warning("grant_hold_unread", extra={"object": object_id, "error": str(exc)[:300]})
        return False


async def _taken_back(granted: GrantedTuple, *, kind: HeldKind, object_id: str) -> None:
    """Take back the tuple a grant wrote once its hold was lost; a failure is logged, since the grant's own failure is
    what its caller hears."""
    try:
        await granted.take_back()
    except Exception as exc:  # noqa: BLE001 — see the docstring: the caller hears the grant's failure, not this one
        log.error("grant_not_taken_back", extra={"kind": kind, "object": object_id, "error": str(exc)[:300]})


class DeleteRun(BaseModel):
    """One attempt running the delete of a project or a warehouse, which its mark names."""

    # `arbitrary_types_allowed` for `database`: a pool is no pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    kind: HeldKind
    object_id: str
    attempt: str
    database: SkipValidation[Database]

    async def require_running(self) -> None:
        """Refuse the next step unless this attempt still runs the delete, renewing its lease where it does, so no other
        attempt takes it over for a lease from now.

        Raises:
            AttemptTakenOverError: Another attempt took the delete over past the lease, or ended it.
        """
        async with self.database.writing() as session:
            await self.require_running_in(session)

    async def require_running_in(self, session: AsyncSession) -> None:
        """:meth:`require_running` in the caller's transaction, whose row lock then holds the attempt until it ends.

        Raises:
            AttemptTakenOverError: Another attempt took the delete over past the lease, or ended it.
        """
        if not await _REGISTRIES[self.kind].renew_its_delete(session, self.object_id, self.attempt):
            raise self.taken_over()

    def taken_over(self) -> AttemptTakenOverError:
        """The refusal a step of this attempt answers once another attempt runs the delete, or ended it."""
        return AttemptTakenOverError(f"another delete of {self.kind} {self.object_id!r} runs now, or ended it; this one changes nothing more")

    @asynccontextmanager
    async def handed_back_on_failure(self) -> AsyncGenerator[None]:
        """Run the block as this attempt's steps, handing the delete back where the block fails."""
        try:
            yield
        except BaseException:
            await self.hand_back()
            raise

    async def hand_back(self) -> None:
        """Leave the delete started and run by no attempt, where this one runs it, so a re-issue takes it at once. A
        failure here is logged: the lease frees the delete instead.

        The request's deadline never refuses this commit: the attempt's mark was a commit of the same request, and a
        request that has begun one is never closed to the rest (``lakehouse.process.request_commits``).
        """
        try:
            async with self.database.writing() as session:
                await _REGISTRIES[self.kind].stop_running_its_delete(session, self.object_id, self.attempt)
        except Exception as exc:  # noqa: BLE001 — handing back is a courtesy the lease stands behind; the delete's own failure is what its caller hears
            log.warning("delete_attempt_not_handed_back", extra={"kind": self.kind, "object": self.object_id, "error": str(exc)[:300]})
