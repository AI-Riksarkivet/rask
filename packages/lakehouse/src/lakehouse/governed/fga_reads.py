"""Reads of the OpenFGA store.

Each one is safe to repeat and is retried on an outage. When OpenFGA still does not answer it raises
`ServiceUnavailableError`, never an empty answer that would read as "no access". A new read must send the clock
(`condition_context`) and ask past OpenFGA's caches (`_fresh_read_options`).

`can_get_metadata` on a project, warehouse or namespace also holds through a grant on anything inside it. To refuse a check
of it, and to list who holds it, OpenFGA reads everything inside, each open read on a datastore connection of its own (v1.18.3
and v1.23.1), so neither is sent. A check asks `visible_from_above`, and then for the containers the subject sees, which
reads what the subject holds (`_sight_from_beneath`); a list names who holds `visible_from_above`, and says so.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Final, NoReturn, override

from lance_namespace import InvalidInputError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import (
    ClientBatchCheckItem,
    ClientBatchCheckRequest,
    ClientCheckRequest,
    ClientExpandRequest,
    ClientListObjectsRequest,
    ClientTuple,
)
from openfga_sdk.client.models.list_users_request import ClientListUsersRequest
from openfga_sdk.constants import CLIENT_MAX_BATCH_SIZE
from openfga_sdk.exceptions import ApiException, ValidationException
from openfga_sdk.models.check_error import CheckError
from openfga_sdk.models.consistency_preference import ConsistencyPreference
from openfga_sdk.models.error_code import ErrorCode
from openfga_sdk.models.fga_object import FgaObject
from openfga_sdk.models.read_request_tuple_key import ReadRequestTupleKey
from openfga_sdk.models.relationship_condition import RelationshipCondition
from openfga_sdk.models.user import User
from openfga_sdk.models.user_type_filter import UserTypeFilter
from pydantic import BaseModel, ConfigDict, Field

from lakehouse.governed.fga_ids import is_object_id, subject_of, user_object
from lakehouse.governed.fga_model import CHILD_EDGE_PARENT_TYPES, container_relation
from lakehouse.governed.fga_resilience import DEFAULT_RETRY, ONE_ATTEMPT, RetryPolicy, UnansweredBatchItemsError, guarded, list_deadline_of


log = logging.getLogger(__name__)


#: The condition parameter that holds the time a grant is judged at. The read supplies it; no tuple may carry it.
CLOCK_PARAMETER: Final = "current_time"

#: The context that asks what a subject holds without a time limit: the last instant OpenFGA can name, when every
#: time-limited grant has ended. Ask with it before letting a caller pass on what it holds, or the new grant would outlive
#: the caller's own.
PAST_EVERY_BOX: Final[frozendict[str, str]] = frozendict({CLOCK_PARAMETER: "9999-12-31T23:59:59.999999999Z"})


def _fresh_read_options(**options: int | str) -> dict[str, int | str | dict[str, int | str]]:
    """The options every read sends, asking past OpenFGA's caches, so that a revoke holds from the next read.

    With the caches on, OpenFGA kept answering a revoked reader's checks and listings (measured on v1.18.3). The SDK
    changes the dict it is handed, so build a new one for each attempt.
    """
    return {"consistency": ConsistencyPreference.HIGHER_CONSISTENCY, **options}


#: The relation that shows an object, and the part of it on a container that no grant inside the container gives.
_SIGHT: Final = "can_get_metadata"
_SIGHT_FROM_ABOVE: Final = "visible_from_above"


def _held_from_beneath_too(relation: str, obj: str) -> bool:
    """Whether a grant on something inside `obj` gives `relation` on it."""
    return relation == _SIGHT and obj.partition(":")[0] in CHILD_EDGE_PARENT_TYPES


def _from_above(relation: str, obj: str) -> str:
    """The relation to send in place of `relation` on `obj`."""
    return _SIGHT_FROM_ABOVE if _held_from_beneath_too(relation, obj) else relation


#: How many checks one batch request carries, which is the SDK's own limit.
CHECKS_PER_BATCH: Final = CLIENT_MAX_BATCH_SIZE
#: The most batch requests one call sends at once: enough for 1,000 checks, the most one question may ask.
_MOST_PARALLEL_BATCHES: Final = 20


def _parallel_batches(checks: int) -> int:
    """How many batch requests to send at once for `checks` checks."""
    return max(1, min(_MOST_PARALLEL_BATCHES, -(-checks // CHECKS_PER_BATCH)))


def reject_stored_clock(tuples: Iterable[ClientTuple]) -> None:
    """Refuse a tuple that carries the time its condition is judged at.

    OpenFGA prefers a stored parameter to the one a check sends, so such a grant would never expire. Deleting one stays
    allowed, or it could not be revoked.

    Raises:
        InvalidInputError: A tuple's condition carries `CLOCK_PARAMETER`.
    """
    for t in tuples:
        condition = t.condition
        if condition is not None and CLOCK_PARAMETER in (condition.context or {}):
            raise InvalidInputError(
                f"condition {condition.name!r} on {t.object}#{t.relation}@{t.user} cannot carry {CLOCK_PARAMETER} on the tuple: it is the "
                "check's clock, supplied per request, and a stored value would override every check's and keep the grant from ever expiring"
            )


#: What OpenFGA answers, with a 400, for a condition it cannot read: the first on a write, the second for a contextual
#: tuple (measured on v1.18.3).
_TUPLE_REFUSED: Final = frozenset({ErrorCode.VALIDATION_ERROR, ErrorCode.INVALID_TUPLE})


@contextmanager
def conditions_judged(tuples: Iterable[ClientTuple]) -> Generator[None]:
    """Wrap the call that sends `tuples`, so a condition OpenFGA cannot read is the caller's mistake and not an outage.

    Any other error passes through as raised.

    Raises:
        InvalidInputError: OpenFGA refused a tuple held under a condition.
    """
    try:
        yield
    except ApiException as exc:
        conditions = [t.condition for t in tuples if t.condition is not None]
        if not conditions or exc.status != HTTPStatus.BAD_REQUEST or exc.code not in _TUPLE_REFUSED:
            raise
        supplied = {parameter for condition in conditions for parameter in condition.context or {}}
        named = sorted(parameter for parameter in supplied if f"'{parameter}'" in exc.error_message)
        held_under = ", ".join(sorted({repr(condition.name) for condition in conditions}))
        unread = f": it cannot read {', '.join(named)}" if named else ""
        raise InvalidInputError(f"OpenFGA refuses the tuple under condition {held_under}{unread}") from exc


def condition_context(context: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The context a read's conditions are judged with: the current time, and `context` on top.

    Without the time OpenFGA denies a time-limited grant that is still valid, and says nothing about why. A
    `current_time` in `context` wins, to ask about another moment. The time must carry a UTC offset, or OpenFGA cannot
    parse it.
    """
    return {CLOCK_PARAMETER: datetime.now(UTC).isoformat(), **(context or {})}


async def check(
    client: OpenFgaClient,
    *,
    user: str,
    relation: str,
    obj: str,
    contextual_tuples: list[ClientTuple] | None = None,
    context: Mapping[str, Any] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> bool:
    """Whether the person or service `user`, a token's subject, has `relation` on `obj` (`table:<uuid>`).

    The other arguments are `check_fga_user`'s, which takes a role or any other subject of the store.
    """
    return await check_fga_user(
        client, fga_user=user_object(user), relation=relation, obj=obj, contextual_tuples=contextual_tuples, context=context, retry=retry
    )


async def check_fga_user(
    client: OpenFgaClient,
    *,
    fga_user: str,
    relation: str,
    obj: str,
    contextual_tuples: list[ClientTuple] | None = None,
    context: Mapping[str, Any] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> bool:
    """Whether `fga_user` has `relation` on `obj`.

    Args:
        client: The store to ask; it carries the timeout of each request.
        fga_user: The subject as the store names it, `type:id` or `type:id#relation`. Pass a token's subject to `check`.
        relation: The relation or permission asked about.
        obj: The object asked about, `type:id`.
        contextual_tuples: Tuples to answer as if the store held them, to try a grant before it is made.
        context: Values the conditions are judged with; the time is now unless it holds `current_time`.
        retry: How an outage is retried.

    Raises:
        InvalidInputError: A contextual tuple carries the clock, or a condition OpenFGA cannot read.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    reject_stored_clock(contextual_tuples or ())

    async def _do_check() -> bool:
        with conditions_judged(contextual_tuples or ()):
            response = await client.check(
                ClientCheckRequest(
                    user=fga_user,
                    relation=_from_above(relation, obj),
                    object=obj,
                    contextual_tuples=contextual_tuples,
                    context=condition_context(context),
                ),
                options=_fresh_read_options(),
            )
        return bool(response.allowed)

    allowed = await guarded(
        client,
        _do_check,
        event="openfga_check_unavailable",
        extra={"relation": relation, "object": obj},
        retry=retry,
    )
    if allowed or not _held_from_beneath_too(relation, obj):
        return allowed
    question = CheckQuestion(fga_user=fga_user, relation=relation, obj=obj, contextual_tuples=tuple(contextual_tuples or ()))
    return (await _sight_from_beneath(client, {obj: question}, context=context, retry=retry, lists={}))[obj]


async def batch_check(
    client: OpenFgaClient,
    *,
    user: str,
    relation: str,
    objects: list[str],
    context: dict[str, Any] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
    lists: SightLists | None = None,
) -> dict[str, bool]:
    """For each of `objects`, whether the token subject `user` has `relation` on it; fails whole as `check_each` does.

    A string that is no object id is answered `False` without being asked: no tuple can name it, and OpenFGA could refuse
    the whole request for it. `lists` is `check_each`'s.
    """
    unaskable = {o: False for o in objects if not is_object_id(o)}
    asked = {o: CheckQuestion(fga_user=user_object(user), relation=relation, obj=o) for o in objects if o not in unaskable}
    if not asked:
        return unaskable
    return unaskable | await check_each(client, asked, context=context, retry=retry, lists=lists)


class CheckQuestion(BaseModel):
    """One question of a `check_each` batch, with the meaning of `check_fga_user`'s arguments."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    fga_user: str
    relation: str
    obj: str
    contextual_tuples: tuple[ClientTuple, ...] = ()
    #: Used in place of the batch's context; `None` for the batch's.
    context: frozendict[str, Any] | None = None


class SightList(BaseModel):
    """One list of the containers of a type that a subject sees."""

    model_config = ConfigDict(frozen=True)

    subject: str
    object_type: str
    #: The key of the one question the list answers, where that question has tuples or a context of its own.
    alone: str | None


#: The lists OpenFGA has answered so far.
type SightLists = dict[SightList, ObjectListing]


async def check_each(
    client: OpenFgaClient,
    questions: Mapping[str, CheckQuestion],
    *,
    context: Mapping[str, Any] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
    lists: SightLists | None = None,
) -> dict[str, bool]:
    """Answer each of `questions` under its key.

    One question OpenFGA answers with an error, or not at all, fails the whole call: the SDK reports it as not allowed,
    which would read as a denial.

    `lists` lets the calls of one request ask for each list once: a call reads the lists in it and adds those it asks for.
    Hand one only to calls with the same `context`, whose questions have no tuples or context of their own.

    Raises:
        InvalidInputError: A contextual tuple carries the clock.
        ServiceUnavailableError: OpenFGA did not answer every question.
    """
    for question in questions.values():
        reject_stored_clock(question.contextual_tuples)
    sent = {key: q.model_copy(update={"relation": _from_above(q.relation, q.obj)}) for key, q in questions.items()}
    answers = await _checked_in_batches(client, sent, context=context, retry=retry)
    unseen = {key: q for key, q in questions.items() if not answers[key] and _held_from_beneath_too(q.relation, q.obj)}
    return answers | await _sight_from_beneath(client, unseen, context=context, retry=retry, lists={} if lists is None else lists)


async def _sight_from_beneath(
    client: OpenFgaClient, questions: Mapping[str, CheckQuestion], *, context: Mapping[str, Any] | None, retry: RetryPolicy, lists: SightLists
) -> dict[str, bool]:
    """Whether a grant inside it shows each question's container, read off OpenFGA's list of the containers its subject sees.

    One list answers every question of a subject about one type. A question with tuples or a context of its own has a list
    of its own. A list that `lists` lacks is asked for and added to it. A container a list at the cap leaves out is checked
    by itself.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer, or stopped a list at its deadline before it named a container asked about.
    """
    answered_by: dict[SightList, dict[str, CheckQuestion]] = {}
    for key, q in questions.items():
        alone = key if q.contextual_tuples or q.context is not None else None
        answered_by.setdefault(SightList(subject=q.fga_user, object_type=q.obj.partition(":")[0], alone=alone), {})[key] = q

    async def _seen(wanted: SightList) -> ObjectListing:
        one = next(iter(answered_by[wanted].values()))
        return await list_fga_user_objects(
            client,
            fga_user=wanted.subject,
            relation=_SIGHT,
            object_type=wanted.object_type,
            contextual_tuples=list(one.contextual_tuples) or None,
            context=one.context or context,
            retry=retry,
        )

    try:
        # A TaskGroup cancels the siblings of a failed list, so no retry loop outlives the refused request.
        async with asyncio.TaskGroup() as group:
            listings = {wanted: group.create_task(_seen(wanted)) for wanted in answered_by if wanted not in lists}
    except* ServiceUnavailableError as outage:
        raise outage.exceptions[0] from None
    lists.update({wanted: task.result() for wanted, task in listings.items()})

    answers: dict[str, bool] = {}
    left_out: dict[str, CheckQuestion] = {}
    for wanted, asked in answered_by.items():
        listing = lists[wanted]
        seen = frozenset(listing.objects)
        for key, q in asked.items():
            if q.obj in seen or not listing.truncated:
                answers[key] = q.obj in seen
            elif listing.timed_out:
                raise ServiceUnavailableError(f"OpenFGA stopped listing what {q.fga_user} sees at its deadline, before it named {q.obj}")
            else:
                left_out[key] = q
    return answers | await _checked_in_batches(client, left_out, context=context, retry=retry)


async def _checked_in_batches(
    client: OpenFgaClient, questions: Mapping[str, CheckQuestion], *, context: Mapping[str, Any] | None, retry: RetryPolicy
) -> dict[str, bool]:
    """Send each of `questions` to OpenFGA as it stands; see `check_each`."""
    if not questions:
        return {}
    # The answers may come back in any order, so each item's correlation id names its question.
    keys = {str(index): key for index, key in enumerate(questions)}
    items = [
        ClientBatchCheckItem(
            user=q.fga_user,
            relation=q.relation,
            object=q.obj,
            correlation_id=correlation_id,
            contextual_tuples=list(q.contextual_tuples) or None,
            context=condition_context(q.context or context),
        )
        for correlation_id, q in zip(keys, questions.values(), strict=True)
    ]

    async def _do_batch_check() -> dict[str, bool]:
        options = _fresh_read_options(max_parallel_requests=_parallel_batches(len(items)))
        response = await client.batch_check(ClientBatchCheckRequest(checks=items), options=options)
        answers = {keys[r.correlation_id]: r for r in response.result if r.correlation_id in keys}
        unanswered: dict[str, CheckError] = {}
        for key in keys.values():
            answer = answers.get(key)
            if answer is None:
                unanswered[key] = _NO_ANSWER
            elif answer.error is not None:
                unanswered[key] = answer.error
        if unanswered:
            raise UnansweredBatchItemsError(unanswered)
        return {key: bool(answer.allowed) for key, answer in answers.items()}

    relations = sorted({q.relation for q in questions.values()})
    return await guarded(client, _do_batch_check, event="openfga_batch_check_unavailable", extra={"relations": relations}, retry=retry)


#: Stands for a question the answer leaves out.
_NO_ANSWER: Final = CheckError(internal_error="internal_error", message="the BatchCheck answer holds no result for this item")


class _Cut(BaseModel):
    """Whether OpenFGA may have left something out of one listing."""

    model_config = ConfigDict(frozen=True)

    truncated: bool
    """The listing is as long as the server's cap, or `timed_out`."""

    timed_out: bool = False
    """The answer took at least the server's deadline."""

    @override
    def __iter__(self) -> NoReturn:
        """Refuse iteration, which on a Pydantic model would walk its field names and values."""
        raise TypeError(f"{type(self).__name__} is not iterable: read its fields, and .truncated for whether it is complete")


def _cut(client: OpenFgaClient, *, answered: int, cap: int, started: float) -> _Cut:
    """Judge one answer of `answered` entries to a question `client` asked at `started`, on the monotonic clock.

    OpenFGA (v1.18.3) stops a listing at its cap and at its deadline, and answers what it found so far as a success. Call
    it inside the attempt that was answered: the retries before it say nothing about this answer.
    """
    timed_out = time.monotonic() - started >= list_deadline_of(client)
    return _Cut(truncated=timed_out or answered >= cap, timed_out=timed_out)


class ObjectListing(_Cut):
    """The objects a subject holds, and whether OpenFGA may have left some out.

    A caller that filters rows by it must tell its own caller when it is `truncated`: rows that person may see are then
    missing from every page.
    """

    objects: list[str]


class UserListing(_Cut):
    """The subjects that hold a relation, sorted, and whether OpenFGA may have left some out."""

    users: list[str]

    also_held_beneath: bool = False
    """Whoever holds a grant on something in the object holds the relation too, and is not listed."""


async def list_objects(
    client: OpenFgaClient,
    *,
    user: str,
    relation: str,
    object_type: str,
    context: Mapping[str, Any] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> ObjectListing:
    """The objects of `object_type` the person or service `user`, a token's subject, has `relation` on.

    `list_fga_user_objects` takes a role or any other subject of the store.
    """
    return await list_fga_user_objects(client, fga_user=user_object(user), relation=relation, object_type=object_type, context=context, retry=retry)


async def list_fga_user_objects(
    client: OpenFgaClient,
    *,
    fga_user: str,
    relation: str,
    object_type: str,
    contextual_tuples: list[ClientTuple] | None = None,
    context: Mapping[str, Any] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> ObjectListing:
    """The objects of `object_type` that `fga_user` has `relation` on, each as `type:id`.

    The arguments and errors are `check_fga_user`'s. An answer that may be cut is marked `truncated`.
    """
    reject_stored_clock(contextual_tuples or ())

    async def _do_list_objects() -> ObjectListing:
        started = time.monotonic()
        response = await client.list_objects(
            ClientListObjectsRequest(
                user=fga_user, relation=relation, type=object_type, contextual_tuples=contextual_tuples, context=condition_context(context)
            ),
            options=_fresh_read_options(),
        )
        objects = list(response.objects)
        cut = _cut(client, answered=len(objects), cap=LIST_OBJECTS_SERVER_CAP, started=started)
        if cut.truncated:
            log.warning(
                "openfga_list_objects_possibly_truncated",
                extra={"relation": relation, "object_type": object_type, "objects": len(objects), "timed_out": cut.timed_out},
            )
        return ObjectListing(objects=objects, truncated=cut.truncated, timed_out=cut.timed_out)

    return await guarded(
        client,
        _do_list_objects,
        event="openfga_list_objects_unavailable",
        extra={"relation": relation, "object_type": object_type},
        retry=retry,
    )


async def whole_object_list(client: OpenFgaClient, *, user: str, relation: str, object_type: str) -> list[str] | None:
    """The objects of `object_type` the token subject `user` has `relation` on; `None` when the list may be incomplete.

    An outage is `None` too and is not retried, so the caller must then check each candidate by itself.
    """
    try:
        listing = await list_objects(client, user=user, relation=relation, object_type=object_type, retry=ONE_ATTEMPT)
    except ServiceUnavailableError:
        return None
    return None if listing.truncated else listing.objects


#: Tuples per page, the most OpenFGA answers in one.
READ_PAGE_SIZE = 100

#: The most pages `read_all_tuples` reads, 50,000 tuples, which it holds in memory.
READ_MAX_PAGES = 500


#: OpenFGA's default `listUsersMaxResults`, where it cuts the answer without saying so.
LIST_USERS_SERVER_CAP: Final = 1000

#: OpenFGA's default `listObjectsMaxResults`, where it cuts the answer without saying so.
LIST_OBJECTS_SERVER_CAP: Final = 1000


def _bare_subject(user: User) -> str | None:
    """One ListUsers answer as a bare id: a token's subject, a role's id, or `"*"` for everyone."""
    if (obj_arm := user.object) is not None:
        return subject_of(obj_arm.id) if obj_arm.type == "user" else str(obj_arm.id)
    if (userset_arm := user.userset) is not None:
        return str(userset_arm.id)
    return "*" if user.wildcard is not None else None


def _fga_user(user: User) -> str | None:
    """One ListUsers answer as the store names it, the form `check_fga_user` takes."""
    if (obj_arm := user.object) is not None:
        return f"{obj_arm.type}:{obj_arm.id}"
    if (userset_arm := user.userset) is not None:
        return f"{userset_arm.type}:{userset_arm.id}#{userset_arm.relation}"
    return f"{user.wildcard.type}:*" if user.wildcard is not None else None


async def list_users(
    client: OpenFgaClient,
    *,
    relation: str,
    obj: str,
    user_type: str = "user",
    user_relation: str | None = None,
    context: dict[str, Any] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> UserListing:
    """Everyone who holds `relation` on `obj`, through a role or a parent too, as bare ids.

    One call asks for one kind of subject. The default is users; `user_type="role", user_relation="assignee"` asks for
    roles. An answer that may be cut is marked `truncated`, and one that leaves out who holds the relation through a grant
    inside `obj` is marked `also_held_beneath`.
    """
    request = _ListUsers(relation=relation, obj=obj, user_type=user_type, user_relation=user_relation, context=context)
    return await _list_users(client, request, render=_bare_subject, retry=retry)


async def list_fga_users(
    client: OpenFgaClient,
    *,
    relation: str,
    obj: str,
    user_type: str = "user",
    user_relation: str | None = None,
    context: dict[str, Any] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> UserListing:
    """`list_users`, with each subject as the store names it: `user:alice`, `role:<id>#assignee`, `user:*`."""
    request = _ListUsers(relation=relation, obj=obj, user_type=user_type, user_relation=user_relation, context=context)
    return await _list_users(client, request, render=_fga_user, retry=retry)


class _ListUsers(BaseModel):
    """The arguments of one ListUsers question."""

    model_config = ConfigDict(frozen=True)

    relation: str
    obj: str
    user_type: str
    user_relation: str | None
    context: dict[str, Any] | None


async def _list_users(client: OpenFgaClient, request: _ListUsers, *, render: Callable[[User], str | None], retry: RetryPolicy) -> UserListing:
    """Ask `request`, and answer each subject as `render` writes it, sorted."""
    obj_type, _, obj_id = request.obj.partition(":")

    async def _do_list_users() -> UserListing:
        started = time.monotonic()
        response = await client.list_users(
            ClientListUsersRequest(
                object=FgaObject(type=obj_type, id=obj_id),
                relation=_from_above(request.relation, request.obj),
                user_filters=[UserTypeFilter(type=request.user_type, relation=request.user_relation)],
                context=condition_context(request.context),
            ),
            options=_fresh_read_options(),
        )
        subjects = [subject for user in response.users or [] if (subject := render(user)) is not None]
        cut = _cut(client, answered=len(subjects), cap=LIST_USERS_SERVER_CAP, started=started)
        if cut.truncated:
            log.warning(
                "openfga_list_users_possibly_truncated",
                extra={"relation": request.relation, "object": request.obj, "subjects": len(subjects), "timed_out": cut.timed_out},
            )
        also_held_beneath = _held_from_beneath_too(request.relation, request.obj)
        return UserListing(users=sorted(subjects), truncated=cut.truncated, timed_out=cut.timed_out, also_held_beneath=also_held_beneath)

    return await guarded(
        client,
        _do_list_users,
        event="openfga_list_users_unavailable",
        extra={"relation": request.relation, "object": request.obj},
        retry=retry,
    )


#: How deep an Expand answer may nest its unions, intersections and differences; this model nests 3. A deeper answer is
#: malformed, and the node it is cut at is marked `truncated`.
_MAX_EXPAND_DEPTH = 32


def _expand_node(node: object, depth: int = 0) -> dict[str, Any]:
    """One node of the SDK's Expand answer as plain dicts, under OpenFGA's own names."""
    if depth >= _MAX_EXPAND_DEPTH:
        log.warning("openfga_expand_depth_capped", extra={"depth": depth, "node": getattr(node, "name", None)})
        return {"name": getattr(node, "name", None), "truncated": True}

    out: dict[str, Any] = {"name": getattr(node, "name", None)}

    if (leaf := getattr(node, "leaf", None)) is not None:
        computed = getattr(leaf, "computed", None)
        ttu = getattr(leaf, "tuple_to_userset", None)
        users = getattr(leaf, "users", None)
        out["leaf"] = {
            "users": list(getattr(users, "users", None) or []) if users is not None else None,
            "computed": getattr(computed, "userset", None) if computed is not None else None,
            "tuple_to_userset": (
                {
                    "tupleset": getattr(ttu, "tupleset", None),
                    "computed": [c.userset for c in (getattr(ttu, "computed", None) or []) if getattr(c, "userset", None)],
                }
                if ttu is not None
                else None
            ),
        }
    if (union := getattr(node, "union", None)) is not None:
        out["union"] = [_expand_node(n, depth + 1) for n in (getattr(union, "nodes", None) or [])]
    if (intersection := getattr(node, "intersection", None)) is not None:
        out["intersection"] = [_expand_node(n, depth + 1) for n in (getattr(intersection, "nodes", None) or [])]
    if (difference := getattr(node, "difference", None)) is not None:
        base = getattr(difference, "base", None)
        subtract = getattr(difference, "subtract", None)
        out["difference"] = {
            "base": _expand_node(base, depth + 1) if base is not None else None,
            "subtract": _expand_node(subtract, depth + 1) if subtract is not None else None,
        }
    return out


async def expand(
    client: OpenFgaClient,
    *,
    relation: str,
    obj: str,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> dict[str, Any]:
    """How `relation` on `obj` is made up, one level deep; `{}` when OpenFGA answers no tree.

    A tree looks like `{"name": "table:<uuid>#reader", "union": [{"leaf": {"users": [...]}}, {"leaf": {"computed": ...}}]}`.
    A leaf that goes on in another relation or a parent object only names it; `expand_tree` follows those.
    """

    async def _do_expand() -> dict[str, Any]:
        response = await client.expand(ClientExpandRequest(relation=relation, object=obj), options=_fresh_read_options())
        tree = getattr(response, "tree", None)
        root = getattr(tree, "root", None) if tree is not None else None
        return _expand_node(root) if root is not None else {}

    return await guarded(
        client,
        _do_expand,
        event="openfga_expand_unavailable",
        extra={"relation": relation, "object": obj},
        retry=retry,
    )


#: The most levels `expand_tree` follows, each of which costs requests. A grant further up is not shown, and the leaf that
#: leads to it is marked `continues`.
MAX_EXPAND_TREE_DEPTH: Final = 6


def _relation_of(userset: str) -> str:
    """The relation in a userset such as `table:<uuid>#reader`, the form Expand answers; a bare relation is returned as is.

    OpenFGA answers 500 when the whole userset is sent as a relation.
    """
    return userset.rpartition("#")[2] or userset


def _object_of(userset: str, fallback: str) -> str:
    """The object in a userset, or `fallback` when it names none."""
    obj = userset.rpartition("#")[0]
    return obj or fallback


class _ExpandWalk:
    """One `expand_tree` walk."""

    def __init__(self, client: OpenFgaClient, *, retry: RetryPolicy, depth_budget: int) -> None:
        self._client = client
        self._retry = retry
        self._depth_budget = depth_budget

    async def walk(self, rel: str, target: str, *, depth: int, path: frozenset[str]) -> dict[str, Any]:
        """Expand `rel` on `target`, and every leaf of the answer that goes on somewhere."""
        key = f"{target}#{rel}"
        # Only what is on the path to this node makes a cycle. Two branches often reach the same relation (under
        # `can_create_tag`, `modifier_effective` and `tagger_effective` both lead to `owner`), and each must show it.
        if key in path:
            return {"name": key, "cycle": True}
        node = await expand(
            self._client,
            relation=rel,
            obj=target,
            retry=self._retry,
        )
        await self._resolve(node, target, depth=depth, path=path | {key})
        return node

    async def _resolve(self, node: dict[str, Any], target: str, *, depth: int, path: frozenset[str]) -> None:
        """Expand, in place, every leaf of `node` that goes on somewhere."""
        await self._resolve_operands(node, target, depth=depth, path=path)
        leaf = node.get("leaf")
        if not leaf:
            return
        if depth >= self._depth_budget:
            _mark_continuing(leaf)
            return
        if (computed := leaf.get("computed")) is not None:
            leaf["expanded"] = [await self.walk(_relation_of(computed), _object_of(computed, target), depth=depth + 1, path=path)]
            return
        if (ttu := leaf.get("tuple_to_userset")) is not None:
            await self._expand_tuple_to_userset(leaf, ttu, target, depth=depth, path=path)

    async def _resolve_operands(self, node: dict[str, Any], target: str, *, depth: int, path: frozenset[str]) -> None:
        """Resolve each operand of the node's union, intersection or difference."""
        for branch in ("union", "intersection"):
            for child in node.get(branch) or []:
                await self._resolve(child, target, depth=depth, path=path)
        if (difference := node.get("difference")) is not None:
            for side in ("base", "subtract"):
                if (child := difference.get(side)) is not None:
                    await self._resolve(child, target, depth=depth, path=path)

    async def _expand_tuple_to_userset(self, leaf: dict[str, Any], ttu: dict[str, Any], target: str, *, depth: int, path: frozenset[str]) -> None:
        """Expand an `X from Y` leaf: relation X on each object that `target`'s Y tuples name."""
        # `tupleset` is `<object>#<relation>`.
        tupleset_relation = str(ttu.get("tupleset") or "").rpartition("#")[2]
        if not tupleset_relation:
            return
        edges = await read_object_tuples(self._client, target, retry=self._retry)
        parents = [t.user for t in edges if t.relation == tupleset_relation]
        expanded: list[dict[str, Any]] = []
        for parent in parents:
            expanded.extend([await self.walk(_relation_of(relation), parent, depth=depth + 1, path=path) for relation in ttu.get("computed") or []])
        leaf["expanded"] = expanded


def _mark_continuing(leaf: dict[str, Any]) -> None:
    """Mark a leaf that goes on somewhere the walk has no levels left to follow."""
    if leaf.get("computed") is not None or leaf.get("tuple_to_userset") is not None:
        leaf["continues"] = True


async def expand_tree(
    client: OpenFgaClient,
    *,
    relation: str,
    obj: str,
    max_depth: int = 1,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> dict[str, Any]:
    """`expand`, with the relations and parent objects its leaves name expanded too, each under its leaf's `expanded`.

    `max_depth` counts levels, 1 being a plain `expand`, and is held to `MAX_EXPAND_TREE_DEPTH`. Where the tree stops
    before its end it says so:

    - `continues` on a leaf: the depth ran out there.
    - `cycle` on a node: it is already on the path to itself, as when two namespaces are each other's parent.
    - `truncated` on a node: OpenFGA's own answer was nested too deep.

    An outage at any step fails the whole call.
    """
    depth_budget = max(1, min(max_depth, MAX_EXPAND_TREE_DEPTH))
    return await _ExpandWalk(client, retry=retry, depth_budget=depth_budget).walk(relation, obj, depth=1, path=frozenset())


class StoredTuple(ClientTuple):
    """A tuple as the store holds it, and since when. A grant repeated keeps its first time; one given a new end has a new time."""

    def __init__(self, *, user: str, relation: str, object: str, condition: RelationshipCondition | None, since: datetime) -> None:  # noqa: A002 — the SDK's own name
        super().__init__(user=user, relation=relation, object=object, condition=condition)
        self.since = since


async def read_object_tuples(client: OpenFgaClient, obj: str, *, retry: RetryPolicy = DEFAULT_RETRY) -> list[StoredTuple]:
    """Every direct tuple on `obj`, or an error as `read_all_tuples` raises it."""
    return await read_all_tuples(client, obj=obj, retry=retry)


async def read_tuples(
    client: OpenFgaClient,
    *,
    user: str | None = None,
    relation: str | None = None,
    obj: str | None = None,
    page_size: int | None = None,
    continuation_token: str | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> tuple[list[StoredTuple], str | None]:
    """One page of the stored tuples that match the filter, and the token of the next page; nothing is derived.

    OpenFGA takes three filters: a whole object (`table:<uuid>`), with or without a user or a relation; a bare type
    (`table:`) with a user; and none at all, for the whole store. It refuses any other, and that refusal is raised as an
    outage, so a caller must not send one.

    Raises:
        InvalidInputError: OpenFGA cannot read `continuation_token`.
        ServiceUnavailableError: OpenFGA did not answer, or refused the filter.
    """
    tuple_key = ReadRequestTupleKey(user=user, relation=relation, object=obj)  # the SDK omits it when every field is None

    async def _do_read_page() -> tuple[list[StoredTuple], str | None]:
        # Built for each attempt: the SDK takes the page size and token out of the dict it is handed.
        options = _fresh_read_options()
        if page_size is not None:
            options["page_size"] = page_size
        if continuation_token:
            options["continuation_token"] = continuation_token
        try:
            response = await client.read(tuple_key, options=options)
        except ValidationException as exc:
            if exc.code != "invalid_continuation_token":
                raise
            raise InvalidInputError("the continuation is not one a page of this read answered") from exc
        # Without its condition a time-limited grant would read as permanent.
        page = [
            StoredTuple(
                user=t.key.user,
                relation=t.key.relation,
                object=t.key.object,
                condition=getattr(t.key, "condition", None),
                since=t.timestamp,
            )
            for t in response.tuples or []
        ]
        token = response.continuation_token
        return page, str(token) if token else None

    return await guarded(
        client,
        _do_read_page,
        event="openfga_read_unavailable",
        extra={"object": obj, "user": user},
        retry=retry,
    )


async def read_all_tuples(
    client: OpenFgaClient, *, user: str | None = None, obj: str | None = None, relation: str | None = None, retry: RetryPolicy = DEFAULT_RETRY
) -> list[StoredTuple]:
    """Every stored tuple that matches the filter, which is `read_tuples`' own.

    The answer is all of them or an error, since a caller that revokes what it is handed would otherwise leave grants
    behind and report success.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer a page, or there are more than `READ_MAX_PAGES`.
    """
    found: list[StoredTuple] = []
    token: str | None = None
    for _ in range(READ_MAX_PAGES):
        page, token = await read_tuples(client, user=user, obj=obj, relation=relation, page_size=READ_PAGE_SIZE, continuation_token=token, retry=retry)
        found.extend(page)
        if not token:
            return found
    log.error("openfga_read_truncated", extra={"object": obj, "user": user, "relation": relation, "max_pages": READ_MAX_PAGES})
    raise ServiceUnavailableError(f"a tuple read (object {obj}, user {user}) exceeded {READ_MAX_PAGES} pages — refusing to answer with a partial set")


async def read_subject_tuples(client: OpenFgaClient, user: str, fga_type: str) -> list[StoredTuple]:
    """Every direct tuple naming `user` on an object of `fga_type`, or an error as `read_all_tuples` raises it."""
    return await read_all_tuples(client, user=user, obj=f"{fga_type}:")


#: How often an object's admins have changed.
ADMIN_REVISION: Final = "admin_revision"
#: A tuple migration the store has run.
TUPLE_MIGRATION: Final = "tuple_migration"
#: Relations that grant nothing, so a count of an object's grants leaves them out.
BOOKKEEPING_RELATIONS: Final = frozenset({ADMIN_REVISION, TUPLE_MIGRATION})


class GrantCensus(BaseModel):
    """How many tuples each object of the store holds."""

    #: `{object_type: {object_id: tuple_count}}`, without `BOOKKEEPING_RELATIONS` and without a project's `child` tuples. A
    #: project that holds nothing else has no administrator, and must count as one without grants.
    counts_by_type: dict[str, dict[str, int]] = Field(default_factory=dict)
    #: The containers that each table, namespace and warehouse names in its own tuples, by object.
    parents: dict[str, list[str]] = Field(default_factory=dict)
    #: The containers whose `child` tuples name each table, namespace and warehouse, by object.
    named_by: dict[str, list[str]] = Field(default_factory=dict)


async def census(client: OpenFgaClient, *, deadline_seconds: float, exclude: Collection[str] = ()) -> GrantCensus:
    """Read the whole store and count each object's tuples, without the objects in `exclude`.

    The count is whole or an error, since an object it missed would be taken for one with no grants. It keeps the counts
    and the links of tables, namespaces and warehouses, those to a container in `exclude` included, and no other tuple. A
    page of 100 tuples took 5.5 ms (measured), so 300 seconds read about 5 million. A request's own deadline does not
    stop this read, so it needs `deadline_seconds`.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer a page, repeated a continuation token, or had more pages when
            `deadline_seconds` passed.
    """
    read = _CensusRead()
    deadline = asyncio.timeout(deadline_seconds)
    try:
        async with deadline:
            return await read.to_the_end(client, exclude=exclude)
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        log.error("openfga_census_deadline_passed", extra={"pages": read.pages, "tuples": read.tuples, "seconds": deadline_seconds})
        raise ServiceUnavailableError(
            f"the store's census had not read its last page after {deadline_seconds} s and {read.tuples} tuples — refusing to answer with a partial set"
        ) from exc


class _CensusRead(BaseModel):
    """A census as far as it has read."""

    counted: GrantCensus = Field(default_factory=GrantCensus)
    #: One string for each container, however many links name it.
    containers: dict[str, str] = Field(default_factory=dict)
    #: The continuation tokens OpenFGA has given so far.
    handed: set[str] = Field(default_factory=set)
    tuples: int = 0

    @property
    def pages(self) -> int:
        """How many pages have been read."""
        return len(self.handed) + 1

    async def to_the_end(self, client: OpenFgaClient, *, exclude: Collection[str]) -> GrantCensus:
        """Read every page and add it to the counts; a repeated token raises, or the read would never end."""
        token: str | None = None
        while True:
            page, token = await read_tuples(client, page_size=READ_PAGE_SIZE, continuation_token=token)
            self.tuples += len(page)
            for item in page:
                self._keep_link(item)
                obj_type, _, obj_id = str(item.object).partition(":")
                if not obj_id or item.relation in BOOKKEEPING_RELATIONS or str(item.object) in exclude or (obj_type, item.relation) == ("project", "child"):
                    continue
                bucket = self.counted.counts_by_type.setdefault(obj_type, {})
                bucket[obj_id] = bucket.get(obj_id, 0) + 1
            if not token:
                log.info("openfga_census_read", extra={"pages": self.pages, "tuples": self.tuples})
                return self.counted
            if token in self.handed:
                log.error("openfga_census_cursor_repeated", extra={"pages": self.pages, "tuples": self.tuples})
                raise ServiceUnavailableError(
                    f"the store's census was handed a continuation token twice after {self.tuples} tuples — refusing to answer with a partial set"
                )
            self.handed.add(token)

    def _keep_link(self, item: ClientTuple) -> None:
        """Keep the tuple when it is half of a link between a table, namespace or warehouse and its container."""
        if item.relation == "child":
            linked, container, links = str(item.user), str(item.object), self.counted.named_by
        elif item.relation == container_relation(str(item.object)):
            linked, container, links = str(item.object), str(item.user), self.counted.parents
        else:
            return
        if linked.startswith(("table:", "namespace:", "warehouse:")):
            links.setdefault(linked, []).append(self.containers.setdefault(container, container))


__all__ = [
    "ADMIN_REVISION",
    "BOOKKEEPING_RELATIONS",
    "CHECKS_PER_BATCH",
    "CLOCK_PARAMETER",
    "LIST_OBJECTS_SERVER_CAP",
    "LIST_USERS_SERVER_CAP",
    "MAX_EXPAND_TREE_DEPTH",
    "PAST_EVERY_BOX",
    "READ_MAX_PAGES",
    "READ_PAGE_SIZE",
    "TUPLE_MIGRATION",
    "CheckQuestion",
    "GrantCensus",
    "ObjectListing",
    "SightLists",
    "StoredTuple",
    "UserListing",
    "batch_check",
    "census",
    "check",
    "check_each",
    "check_fga_user",
    "condition_context",
    "expand",
    "expand_tree",
    "list_fga_user_objects",
    "list_fga_users",
    "list_objects",
    "list_users",
    "read_all_tuples",
    "read_object_tuples",
    "read_subject_tuples",
    "read_tuples",
    "reject_stored_clock",
    "whole_object_list",
]
