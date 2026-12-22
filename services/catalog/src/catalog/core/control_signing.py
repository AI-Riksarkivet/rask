"""Signs a control event with the catalog's own key, declaring the person it was made for."""

from typing import Any

from lakehouse.events.control_emit import ControlSign
from lakehouse.events.signing import SigningKey, attach_control_signature
from lakehouse.governed.signing_key import SigningKeyHolder


#: How a control event names a person as its actor (`catalog.api.security.actor_of`).
_PERSON_ACTOR_PREFIX = "user:"


def control_sign(holder: SigningKeyHolder[SigningKey]) -> ControlSign:
    """The catalog's control signer, which reads its key from `holder` on every event.

    An event whose actor is a person is signed on their behalf, because the catalog authenticated them and holds no
    credential of theirs. The signer raises `SigningKeyUnavailableError` while `holder` has no key.
    """

    def sign(envelope: dict[str, Any]) -> dict[str, Any]:
        actor = envelope.get("actor")
        person = actor if isinstance(actor, str) and actor.startswith(_PERSON_ACTOR_PREFIX) else None
        return attach_control_signature(envelope, key=holder.key(), identity=holder.identity, on_behalf_of=person)

    return sign
