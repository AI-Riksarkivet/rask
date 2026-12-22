"""The one rule deciding whether a value names a person, so that a notifier may address them.

Run-event builders, the door that accepts the claim and any notifier (`docs/COMMIT-EVENTS.md` § Telling people) must apply
the same rule: a value one side admits and another drops is a person who is never told.
"""

from lakehouse.governed.principal import Principal


def is_person_subject(value: str | None) -> bool:
    """Whether `value` is one person's principal key.

    A machine's principal is not, nor is anything that is no principal: a role or engine name, `*`, an OpenFGA object id,
    or the anonymous subject.
    """
    if not value:
        return False
    try:
        return not Principal.parse(value).is_machine
    except ValueError:
        return False


__all__ = [
    "is_person_subject",
]
