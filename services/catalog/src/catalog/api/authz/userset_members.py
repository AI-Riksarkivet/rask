"""Questions about a userset, such as `role:<id>#assignee`, asked as one of its members.

Asked about the userset itself, OpenFGA reports authority no member has: managed access is stored as `user:*`, which a
userset never matches, so the userset would be answered grant rights every member is refused.
"""

from typing import Final

from lance_namespace import InvalidInputError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientTuple

from lakehouse.governed import fga_model, fga_reads


#: The user a userset is asked about as. Every real principal's user holds a `~`, so no stored tuple names this one and
#: it holds only what membership gives.
A_MEMBER: Final = "user:a-member"


def as_a_member(subject: str) -> tuple[str, list[ClientTuple]]:
    """The user to ask about in place of `subject`, and the contextual tuples to ask under.

    A user or a wildcard is asked about as itself, a userset as `A_MEMBER` made a member of it.

    Raises:
        InvalidInputError: The userset's relation takes no user, so it has no member a question can stand for.
    """
    if "#" not in subject:
        return subject, []
    userset_object, _, userset_relation = subject.partition("#")
    require_a_member(userset_object.partition(":")[0], userset_relation)
    return A_MEMBER, [ClientTuple(user=A_MEMBER, relation=userset_relation, object=userset_object)]


async def held_by_members(client: OpenFgaClient, listed: list[str], *, relation: str, obj: str) -> list[str]:
    """`listed` without the usersets whose members do not hold `relation` on `obj`; a user or a wildcard always stays.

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
    """Refuse a userset no user can be a member of.

    Raises:
        InvalidInputError: The model defines no `userset_relation` on `userset_type`, or that relation takes no user.
    """
    if not fga_model.defines(userset_type, userset_relation):
        raise InvalidInputError(
            f"a {userset_type}#{userset_relation} userset names no relation the model defines: {userset_type!r} has no {userset_relation!r}"
        )
    if not fga_model.admits(userset_type, userset_relation, A_MEMBER):
        raise InvalidInputError(f"a {userset_type}#{userset_relation} userset has no member a question can stand for: {userset_relation!r} takes no user")
