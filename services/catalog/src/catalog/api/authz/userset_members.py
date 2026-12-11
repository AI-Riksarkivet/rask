"""A userset asked about as one of its members: what a role's assignees hold by being assignees.

Every door checks the person, never the userset, so a question about ``role:<id>#assignee`` answered for the userset
itself reports authority no assignee holds: managed access is stored as ``user:*``, which a userset never meets, so under
it OpenFGA answers the userset ``manage_grants``, ``can_grant_*`` and ``can_move`` where each member is refused them. The
access doors that answer whether a subject holds a relation (``access/check``, and the estate admin's ``check``,
``simulate``, ``list-objects`` and ``list-users``) ask about a userset through :func:`as_a_member`.
"""

from typing import Final

from lance_namespace import InvalidInputError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientTuple

from lakehouse.governed import fga_model, fga_reads


#: The user a userset is asked about as. No principal is it, since every principal's user carries a ``~``
#: (``Principal.parse``), so no stored tuple names it: it holds what a member holds by being one, and nothing else.
A_MEMBER: Final = "user:a-member"


def as_a_member(subject: str) -> tuple[str, list[ClientTuple]]:
    """The user a question about ``subject`` asks about, with the contextual tuples it is asked under: a user or a
    wildcard as itself, and a userset as :data:`A_MEMBER` made a member of it.

    Raises:
        InvalidInputError: The userset's relation takes no user, so it has no member a question can stand for.
    """
    if "#" not in subject:
        return subject, []
    userset_object, _, userset_relation = subject.partition("#")
    require_a_member(userset_object.partition(":")[0], userset_relation)
    return A_MEMBER, [ClientTuple(user=A_MEMBER, relation=userset_relation, object=userset_object)]


async def held_by_members(client: OpenFgaClient, listed: list[str], *, relation: str, obj: str) -> list[str]:
    """``listed`` without each userset whose members do not hold ``relation`` on ``obj``, asked in one BatchCheck; a
    user or a wildcard stays as listed.

    Raises:
        InvalidInputError: A listed userset's relation takes no user.
        ServiceUnavailableError: OpenFGA did not answer every question.
    """
    questions: dict[str, fga_reads.CheckQuestion] = {}
    for subject in listed:
        if "#" in subject:
            asked, membership = as_a_member(subject)
            questions[subject] = fga_reads.CheckQuestion(fga_user=asked, relation=relation, obj=obj, contextual_tuples=tuple(membership))
    held = await fga_reads.check_each(client, questions)
    return [subject for subject in listed if held.get(subject, True)]


def require_a_member(userset_type: str, userset_relation: str) -> None:
    """Refuse a userset ``<userset_type>:<id>#<userset_relation>`` whose relation the model does not define on its type, or
    takes no user.

    Raises:
        InvalidInputError: The model defines no ``userset_relation`` on ``userset_type``, or that relation takes no user.
    """
    if not fga_model.defines(userset_type, userset_relation):
        raise InvalidInputError(
            f"a {userset_type}#{userset_relation} userset names no relation the model defines: {userset_type!r} has no {userset_relation!r}"
        )
    if not fga_model.admits(userset_type, userset_relation, A_MEMBER):
        raise InvalidInputError(f"a {userset_type}#{userset_relation} userset has no member a question can stand for: {userset_relation!r} takes no user")
