"""The settings a verifying bus door reads: its mode, and the identities that sign the lakehouse's events."""

from typing import Self

from pydantic import Field, model_validator

from lakehouse.events.control_events import ControlSigner
from lakehouse.events.door_verdict import DoorMode


class EventSignerSettings:
    """Who may sign a lineage event.

    `event_signers` are the identities whose keys may sign, and `event_delegators` those among them that may sign for a
    person. A plain mixin, so it takes the host class's own `model_config`.
    """

    event_signers: frozenset[str] = Field(default=frozenset(), alias="RASK_EVENT_SIGNERS")
    event_delegators: frozenset[str] = Field(default=frozenset(), alias="RASK_EVENT_DELEGATORS")


class SignatureDoorSettings(EventSignerSettings):
    """A verifying door's mode, and the identities that sign as each control role.

    An unknown role name fails at startup, since every event of that role would otherwise be refused.
    """

    signature_doors: DoorMode = Field(default=DoorMode.OFF, alias="RASK_SIGNATURE_DOORS")
    control_signer_roles: dict[ControlSigner, frozenset[str]] = Field(default_factory=dict, alias="RASK_CONTROL_SIGNER_ROLES")

    @model_validator(mode="after")
    def _a_verifying_door_names_its_signers(self) -> Self:
        """Refuse a verifying door with no signers, which would refuse every honest event."""
        if self.signature_doors is not DoorMode.OFF and not self.event_signers:
            raise ValueError(f"RASK_SIGNATURE_DOORS={self.signature_doors} needs RASK_EVENT_SIGNERS: a door would verify against no signer")
        return self


__all__ = [
    "EventSignerSettings",
    "SignatureDoorSettings",
]
