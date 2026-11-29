"""How the catalog signs a control event: as itself, declaring the person it authenticated ([[XC-078]]).

The control emitter is the one signer: it signs each event before it writes it as a row the catalog owes the bus
(`catalog.services.owed_control`). The relay of events owed signs nothing; it publishes only rows that verify as signed
by this catalog (`catalog.api.events_relay`).
"""

from typing import Any

from lakehouse.events.control_emit import ControlSign
from lakehouse.events.signing import SigningKey, attach_control_signature
from lakehouse.governed.signing_key import SigningKeyHolder


#: How a control event names a PERSON as its actor, which is how `lakehouse.events.signing` reads one too. The catalog stamps
#: every caller its door authenticated as the OpenFGA user it is (`catalog.api.security.actor_of`), and no actor at all
#: when it authenticated nobody.
_PERSON_ACTOR_PREFIX = "user:"


def control_sign(holder: SigningKeyHolder[SigningKey]) -> ControlSign:
    """The catalog's control signer over its own key holder.

    A person actor is signed for under a declared delegation (`onBehalfOf` = the whole `user:` actor): the catalog
    authenticated them and holds no credential of theirs, so it attests rather than impersonates. An event with no actor
    is the catalog acting for itself and declares none. The key is read from the holder on every event, so a holder that
    has lost its key raises `SigningKeyUnavailableError` instead of signing with a key its identity no longer lists.
    """

    def sign(envelope: dict[str, Any]) -> dict[str, Any]:
        actor = envelope.get("actor")
        person = actor if isinstance(actor, str) and actor.startswith(_PERSON_ACTOR_PREFIX) else None
        return attach_control_signature(envelope, key=holder.key(), identity=holder.identity, on_behalf_of=person)

    return sign
