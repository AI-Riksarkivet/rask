"""Who administers a project, and changing that without leaving a project nobody administers.

A project is administered by each person its `admin` tuples reach through any chain of roles. If they reach nobody, nobody
inside the project can grant on it or delete it, and a role that holds `admin` may reach nobody.

Every change to a project's `admin` tuples or to who is in a role must go through `confer` or `withdraw`. Each judges what
it read and commits in one Write that moves the project's `admin_revision`. The store refuses that Write if another change
moved the revision first, so two changes judged on the same read cannot both commit.
"""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Final

from lance_namespace import ConcurrentModificationError, InvalidInputError
from pydantic import BaseModel, ConfigDict

from catalog.services.roles import ASSIGNEE
from lakehouse.governed import fga_reads, fga_writes


if TYPE_CHECKING:
    from openfga_sdk.client import OpenFgaClient


ADMIN: Final = "admin"
#: Attempts a change gets: a second one after another change moved what the first read.
READS: Final = 2
#: OpenFGA's default `maxTuplesPerWrite`, which counts writes and deletes together.
_TUPLES_PER_WRITE: Final = 100

#: The most roles in a chain of nested roles. OpenFGA refuses a check that takes too many rewrites, and every check through
#: such a chain answers 503. On OpenFGA 1.18.3 the limit is 17 roles above the deepest table a door makes; 10 leaves 7 levels
#: for relations the model may gain.
MAX_ROLE_CHAIN: Final = 10

#: The rungs beside `admin` that only a project's admin may grant, so a holder of one cannot make another.
_ONLY_AN_ADMIN_GRANTS: Final = frozenset({"security_admin", "role_creator"})

#: A rung on a project, as `(relation, project)`.
type ProjectRung = tuple[str, str]

#: Called with the rungs on projects that a change gives its subject, or takes. Raises to refuse the caller.
type Permit = Callable[[list[ProjectRung]], Awaitable[None]]


def is_admin(t: fga_writes.ClientTuple) -> bool:
    """Whether `t` is a project's `admin` tuple."""
    return t.relation == ADMIN and t.object.startswith("project:")


def is_assignment(t: fga_writes.ClientTuple) -> bool:
    """Whether `t` assigns its subject to a role."""
    return t.relation == ASSIGNEE and t.object.startswith("role:")


def _role_of(subject: str) -> str | None:
    """The role in a `role:<id>#assignee` subject, or `None` for any other subject."""
    role, _, relation = subject.partition("#")
    return role if relation == ASSIGNEE and role.startswith("role:") else None


def revision_number(subject: str) -> int:
    """The `n` of a `revision:<n>` subject, or 0 where it names no number."""
    _, _, number = subject.partition(":")
    return int(number) if number.isdigit() else 0


def next_revision(tuples: list[fga_writes.ClientTuple], obj: str) -> tuple[fga_writes.ClientTuple, list[fga_writes.ClientTuple]]:
    """The `admin_revision` tuple a change to project `obj` writes, and the ones it deletes.

    A Write that carries both commits only while the revision is still the one in `tuples`.
    """
    revisions = [t for t in tuples if t.object == obj and t.relation == fga_reads.ADMIN_REVISION]
    following = 1 + max((revision_number(t.user) for t in revisions), default=0)
    moved = fga_writes.ClientTuple(user=f"revision:{following}", relation=fga_reads.ADMIN_REVISION, object=obj)
    return moved, [fga_writes.ClientTuple(user=t.user, relation=t.relation, object=obj) for t in revisions]


#: The grants a change takes away, each `(subject, object)`.
type Withdrawn = frozenset[tuple[str, str]]


class Administration(BaseModel):
    """One project's own tuples, and every role its `admin` reaches.

    `tuples` must be read before any role. The revision among them then makes the store refuse a Write if anything here
    changed after that read.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    project: str
    tuples: list[fga_writes.ClientTuple]
    #: The direct assignees of each role the project's `admin` reaches.
    assignees: dict[str, frozenset[str]]

    def bears(self, role: str) -> bool:
        """Whether being in `role` makes one an administrator of the project."""
        return role in self.assignees

    def _reached(self, without: Withdrawn) -> set[tuple[str, str]]:
        """The grants the project's `admin` passes through once `without` is gone. Roles may hold each other in a ring."""
        pending = [(t.user, self.project) for t in self.tuples if t.object == self.project and t.relation == ADMIN]
        reached: set[tuple[str, str]] = set()
        walked: set[str] = set()
        while pending:
            subject, obj = pending.pop()
            if (subject, obj) in without:
                continue
            reached.add((subject, obj))
            role = _role_of(subject)
            if role is None or role in walked:
                continue
            walked.add(role)
            pending.extend((assignee, role) for assignee in self.assignees.get(role, ()))
        return reached

    def survives(self, without: Withdrawn) -> bool:
        """Whether the change may go ahead: `without` takes nothing the `admin` passes through, or a person is still reached."""
        left = self._reached(without)
        return left == self._reached(frozenset()) or any(subject.startswith("user:") for subject, _ in left)


async def _on(client: OpenFgaClient, obj: str, relation: str) -> set[str]:
    return {t.user for t in await fga_reads.read_object_tuples(client, obj) if t.object == obj and t.relation == relation}


async def administration(client: OpenFgaClient, project: str) -> Administration:
    """Read `project`'s own tuples, and then each role its `admin` reaches."""
    tuples = await fga_reads.read_object_tuples(client, project)
    assignees: dict[str, frozenset[str]] = {}
    pending = [role for t in tuples if t.object == project and t.relation == ADMIN and (role := _role_of(t.user)) is not None]
    while pending:
        role = pending.pop()
        if role in assignees:
            continue
        assignees[role] = frozenset(await _on(client, role, ASSIGNEE))
        pending.extend(nested for assignee in assignees[role] if (nested := _role_of(assignee)) is not None)
    return Administration(project=project, tuples=tuples, assignees=assignees)


async def _held_on_projects(client: OpenFgaClient, role: str) -> set[ProjectRung]:
    """Every rung on a project granted to `role`, or to a role it is nested in at any depth."""
    held: set[ProjectRung] = set()
    pending, asked = [role], set[str]()
    while pending:
        current = pending.pop()
        if current in asked:
            continue
        asked.add(current)
        subject = f"{current}#{ASSIGNEE}"
        held.update((t.relation, t.object) for t in await fga_reads.read_subject_tuples(client, subject, "project"))
        pending.extend(t.object for t in await fga_reads.read_subject_tuples(client, subject, "role") if is_assignment(t))
    return held


async def _chain(role: str, following: Callable[[str], Awaitable[set[str]]]) -> int:
    """How many roles the longest chain from `role` along `following` holds, itself included.

    A role reached two ways counts at the deeper one, since a permission check walks every way. A ring has no end, so the
    walk stops once past `MAX_ROLE_CHAIN`.
    """
    asked: dict[str, set[str]] = {}
    depth, level = 0, {role}
    while level and depth <= MAX_ROLE_CHAIN:
        depth += 1
        asked |= {current: await following(current) for current in level - asked.keys()}
        level = {further for current in level for further in asked[current]}
    return depth


async def refuse_a_chain_past_the_bound(client: OpenFgaClient, target: fga_writes.ClientTuple) -> None:
    """Refuse to nest one role in another where a chain through both would pass `MAX_ROLE_CHAIN`, or they would form a ring.

    Any other tuple passes. Two nestings that are each judged before the other is written can pass the bound together, unless
    the Write is arbitrated as `confer`'s is.

    Raises:
        InvalidInputError: The chain would be too long, or a ring.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    nested = _role_of(target.user)
    if nested is None or not is_assignment(target):
        return

    async def held_by(role: str) -> set[str]:
        holders = {t.object for t in await fga_reads.read_subject_tuples(client, f"{role}#{ASSIGNEE}", "role") if is_assignment(t)}
        # The assignment itself is counted too, so that a ring it would close is found.
        return holders | {target.object} if role == nested else holders

    async def holds(role: str) -> set[str]:
        return {inner for assignee in await _on(client, role, ASSIGNEE) if (inner := _role_of(assignee)) is not None}

    if await _chain(target.object, held_by) + await _chain(nested, holds) > MAX_ROLE_CHAIN:
        raise InvalidInputError(
            f"{nested} in {target.object} makes a chain of more than {MAX_ROLE_CHAIN} roles, or a ring of roles holding each other, "
            "deeper than a permission check follows: assign its people, or a role nested less deep"
        )


async def _affected(client: OpenFgaClient, targets: list[fga_writes.ClientTuple]) -> tuple[dict[str, Administration], list[ProjectRung]]:
    """What `administrations` answers, and the rungs of `_ONLY_AN_ADMIN_GRANTS` that being in a role of `targets` gives."""
    projects: list[str] = []
    held: set[ProjectRung] = set()
    for target in targets:
        if is_admin(target):
            projects.append(target.object)
            continue
        projects.extend(sorted(user for user in await _on(client, target.object, "project") if user.startswith("project:")))
        rungs = await _held_on_projects(client, target.object)
        projects.extend(sorted(project for relation, project in rungs if relation == ADMIN))
        held |= rungs
    scope = {project: await administration(client, project) for project in dict.fromkeys(projects)}
    return scope, sorted(rung for rung in held if rung[0] in _ONLY_AN_ADMIN_GRANTS)


async def administrations(client: OpenFgaClient, targets: list[fga_writes.ClientTuple]) -> dict[str, Administration]:
    """The administration of every project a change to `targets` can touch, by project.

    That is an `admin` tuple's own project, and for a role assignment the role's project and each one the role administers,
    itself or through the roles it is nested in.
    """
    scope, _ = await _affected(client, targets)
    return scope


def touched(scope: dict[str, Administration], targets: list[fga_writes.ClientTuple]) -> list[ProjectRung]:
    """The `admin` of each project of `scope` whose administrators `targets` change."""
    return [(ADMIN, project) for project, held in sorted(scope.items()) if any(t.object == project or held.bears(t.object) for t in targets)]


async def _held(client: OpenFgaClient, targets: list[fga_writes.ClientTuple]) -> list[fga_writes.ClientTuple]:
    """The `targets` the store holds now."""
    held = {obj: await fga_reads.read_object_tuples(client, obj) for obj in dict.fromkeys(t.object for t in targets)}
    return [t for t in targets if any(h.user == t.user and h.relation == t.relation and h.object == t.object for h in held[t.object])]


def _revisions(scope: dict[str, Administration]) -> tuple[list[fga_writes.ClientTuple], list[fga_writes.ClientTuple]]:
    """The revision tuples a change to every project in `scope` writes, and those it deletes."""
    moves = [next_revision(held.tuples, project) for project, held in scope.items()]
    return [moved for moved, _ in moves], [t for _, replaced in moves for t in replaced]


def _fits(scope: dict[str, Administration], targets: list[fga_writes.ClientTuple]) -> bool:
    """Whether `targets` and the revisions of `scope` fit in one Write."""
    moved, stale = _revisions(scope)
    return len(targets) + len(moved) + len(stale) <= _TUPLES_PER_WRITE


def _refuse_a_change_past_one_write(scope: dict[str, Administration], target: fga_writes.ClientTuple) -> None:
    if not _fits(scope, [target]):
        raise InvalidInputError(
            f"{target.object} administers {len(scope)} projects, more than one change can arbitrate — remove it from the roles holding their admin first"
        )


async def _commit(
    client: OpenFgaClient,
    scope: dict[str, Administration],
    *,
    deletes: list[fga_writes.ClientTuple],
    writes: list[fga_writes.ClientTuple],
    actor: str,
    origin: fga_writes.TupleOrigin,
) -> bool:
    """Apply the change and move every revision in `scope`, in one Write. `False` if another change came first."""
    moved, stale = _revisions(scope)
    return await fga_writes.commit_unless_changed(client, deletes=[*deletes, *stale], writes=[*writes, *moved], actor=actor, origin=origin)  # noqa: TID251


async def confer(client: OpenFgaClient, target: fga_writes.ClientTuple, *, actor: str, origin: fga_writes.TupleOrigin, permit: Permit | None = None) -> bool:
    """Write `target`, a project's `admin` tuple or a role assignment. `False` if it was already held.

    `permit` is called with the `admin`, `security_admin` and `role_creator` the tuple gives its subject on any project, on
    the same read the Write is judged by. A role confers what every role it is nested in holds, at any depth.

    Raises:
        ConcurrentModificationError: Other changes moved the administrations it touches, twice.
        InvalidInputError: It touches more projects than one Write can move, or nests a role past `MAX_ROLE_CHAIN` or in a
            ring.
    """
    for _ in range(READS):
        scope, only_an_admin_grants = await _affected(client, [target])
        if permit is not None:
            await permit([*touched(scope, [target]), *only_an_admin_grants])
        if await _held(client, [target]):
            return False
        await refuse_a_chain_past_the_bound(client, target)
        _refuse_a_change_past_one_write(scope, target)
        if await _commit(client, scope, deletes=[], writes=[target], actor=actor, origin=origin):
            return True
    raise ConcurrentModificationError(f"who administers the project of {target.object} changed while this grant ran, twice — read again and retry")


async def withdraw(
    client: OpenFgaClient, targets: list[fga_writes.ClientTuple], *, actor: str, origin: fga_writes.TupleOrigin, permit: Permit | None = None
) -> list[fga_writes.ClientTuple]:
    """Delete `targets`, project `admin` tuples and role assignments, and return those this call removed.

    `permit` is called with the `admin` they take from anyone on any project, and with no other rung: a project's security
    admin may take the rest away. More targets than one Write takes are removed in halves, so when a later half is
    refused the earlier ones stay removed.

    Raises:
        ConcurrentModificationError: The removal would leave a project whose `admin` reaches no person, or other changes moved
            the administrations it touches, twice.
        InvalidInputError: One target touches more projects than one Write can move.
    """
    for _ in range(READS):
        scope = await administrations(client, targets)
        if permit is not None:
            await permit(touched(scope, targets))
        held = await _held(client, targets)
        if not held:
            return []
        if not _fits(scope, held):
            if len(held) == 1:
                _refuse_a_change_past_one_write(scope, held[0])
            half = len(held) // 2
            first = await withdraw(client, held[:half], actor=actor, origin=origin, permit=permit)
            return [*first, *await withdraw(client, held[half:], actor=actor, origin=origin, permit=permit)]
        gone = frozenset((t.user, t.object) for t in held)
        if stranded := sorted(project for project, standing in scope.items() if not standing.survives(gone)):
            raise ConcurrentModificationError(
                f"{', '.join(sorted({t.user for t in held}))} is the last administrator {', '.join(stranded)} reaches — "
                "grant another admin first, or nobody will be able to administer or delete it"
            )
        if await _commit(client, scope, deletes=held, writes=[], actor=actor, origin=origin):
            return held
    raise ConcurrentModificationError("who administers the project changed while this removal ran, twice — read again and retry")
