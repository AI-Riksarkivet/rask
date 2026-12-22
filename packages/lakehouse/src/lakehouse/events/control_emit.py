"""Control events signed by a service that writes and publishes none itself.

The service signs the event of a change it asks the catalog to make, and sends it with the request. The catalog's door
writes the event's row with the change, so an event the service cannot sign leaves the change unmade.
"""

from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from lakehouse.events.control_events import CatalogControlEvent


#: Signs one control event as the emitting service: takes the event's JSON and returns a copy carrying `rask_signature`.
#: Raises `SigningKeyUnavailableError` while the service's key is unresolved.
type ControlSign = Callable[[dict[str, Any]], dict[str, Any]]


# Runtime-checkable because pydantic validates a field of this type with `isinstance`.
@runtime_checkable
class ControlEmitter(Protocol):
    """Makes the control events a service sends with its requests to the catalog."""

    def signed(self, event: CatalogControlEvent) -> dict[str, Any]:
        """`event` as its row carries it."""
        ...


class NoopControlEmitter:
    """The emitter of a service that signs nothing. A relay that verifies signatures refuses its events."""

    def signed(self, event: CatalogControlEvent) -> dict[str, Any]:
        return event.model_dump(mode="json")


class SigningControlEmitter:
    """The emitter of a service that signs its events with `sign`."""

    def __init__(self, sign: ControlSign) -> None:
        self._sign = sign

    def signed(self, event: CatalogControlEvent) -> dict[str, Any]:
        """`event` as its row carries it.

        Raises:
            SigningKeyUnavailableError: The service's key is unresolved.
        """
        return self._sign(event.model_dump(mode="json"))


def make_control_emitter(*, enabled: bool, sign: ControlSign | None) -> ControlEmitter:
    """The emitter `enabled` selects.

    `sign` has no default, so that every service states whether it signs.
    """
    if enabled and sign is not None:
        return SigningControlEmitter(sign)
    return NoopControlEmitter()


__all__ = [
    "ControlEmitter",
    "ControlSign",
    "NoopControlEmitter",
    "SigningControlEmitter",
    "make_control_emitter",
]
