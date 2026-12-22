"""The catalog's control event: a notice that a grant, project, warehouse, policy, namespace, table, role or label changed.

An event tells a consumer to read again. It is never the state itself, since one may be dropped, repeated or late.
Clients read it by its published contract, `docs/COMMIT-EVENTS.md`.
"""

from datetime import UTC, datetime
from typing import Any, Literal, assert_never
from uuid import uuid7

from pydantic import BaseModel, ConfigDict, Field


#: The topic control events are published on. A breaking schema change takes a new version.
CONTROL_TOPIC = "catalog.control.v1"

#: What happened; each member is its wire value. An event is targeted, naming a person in `extra.subject`, when it changes
#: what that person may or must do. An event that only changes an object names nobody.
type ControlAction = Literal[
    "grant_added",
    "grant_revoked",
    "project_created",
    "project_deleted",
    "project_protected",
    "project_unprotected",
    "warehouse_created",
    # `extra` holds the settings that changed, as they were (`before`) and as they are (`after`).
    "warehouse_updated",
    "warehouse_activated",
    "warehouse_deactivated",
    "warehouse_deleted",
    "warehouse_protected",
    "warehouse_unprotected",
    "policy_set",
    "policy_deleted",
    "namespace_created",
    "namespace_dropped",
    "table_created",
    "table_dropped",
    "table_renamed",
    "table_registered",
    "table_deregistered",
    "table_declared",
    "table_protected",
    "table_unprotected",
    "namespace_protected",
    "namespace_unprotected",
    "table_undropped",
    # One event for the whole recovered subtree, on its root.
    "namespace_undropped",
    # A dropped object's grace period ran out and maintenance deleted it: the last event the object produces. `extra`
    # holds `expires_at` and `bytes_deleted`.
    "table_purged",
    "namespace_purged",
    "table_branch_created",
    "table_branch_deleted",
    "table_tag_created",
    "table_tag_updated",
    "table_tag_deleted",
    # Targeted, one event per person: the requester and each table owner. At `extra.due_at` the release deletes the tags
    # and recreates the branches that pin the erased rows, and a branch's own commits are lost.
    "erasure_release_scheduled",
    # `object_id` and `extra.subject` are the OpenFGA user removed. A notifier erases what it keeps for that person.
    "principal_deleted",
    # `object_id` is `role:<uuid>`; `extra` holds its `project` and `name`.
    "role_created",
    # Its description changed: `extra.before` and `extra.after`, each null for none.
    "role_updated",
    "role_deleted",
    # The first pair names the definition (`label:<uuid>`, `extra.project`, `extra.name`, and `extra.renamed_from` where it
    # was renamed), the others the object it is attached to (`extra.label`, and `extra.value` where the label carries one).
    "label_defined",
    "label_deleted",
    "table_labelled",
    "table_unlabelled",
    "namespace_labelled",
    "namespace_unlabelled",
    # `extra.version` is the contract's own version.
    "table_contract_set",
    "table_contract_deleted",
]

#: The kind of object the action is about.
type ControlObjectType = Literal["project", "grant", "warehouse", "policy", "namespace", "table", "principal", "role", "label"]


class CatalogControlEvent(BaseModel):
    """One control-plane change, published after it succeeded.

    `actor` is only a claim until the event's `rask_signature` is verified. The model ignores that member, so a signed
    and an unsigned event parse alike.
    """

    #: The same on every redelivery. Time-ordered (UUIDv7).
    event_id: str = Field(default_factory=lambda: uuid7().hex)
    #: UTC.
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    action: ControlAction
    object_type: ControlObjectType
    #: The object as OpenFGA holds it: `warehouse:acme`, `table:<uuid>`, `namespace:<uuid>`. For a grant or a policy, the
    #: object it is scoped to. A table that has no uuid is named `table:<name>`, with no `object_uuid`.
    object_id: str
    #: The table's or namespace's name when the event was emitted (`db1$t`); `None` for any other object.
    object_name: str | None = None
    #: The uuid of the table or namespace, or of the one a grant or policy is scoped to. A rename keeps it.
    object_uuid: str | None = None
    #: The uuid of the namespace that object is in; `None` for a top-level namespace.
    namespace_uuid: str | None = None
    #: Who made the change, as an OpenFGA user (`user:` and the percent-encoded principal key), or a service's own name
    #: such as `system:declaration`. `None` when a service acted for itself or nobody was authenticated.
    actor: str | None = None
    #: Detail of the action, kept small: a grant's `{relation, subject}`, a rename's `{from, to}`. A `subject` is an
    #: OpenFGA user, spelled as `actor` is, or a userset.
    extra: dict[str, Any] = Field(default_factory=dict)


class ControlUuids(BaseModel):
    """The uuids a control event names its object by: a table's or namespace's own, and its namespace's."""

    model_config = ConfigDict(frozen=True)

    object_uuid: str | None = None
    namespace_uuid: str | None = None


#: A service that signs the control actions it emits. Also a key of `RASK_CONTROL_SIGNER_ROLES`, which lists each role's
#: signing identities.
type ControlSigner = Literal["catalog", "maintenance"]


def control_signer_role(action: ControlAction) -> ControlSigner:
    """The role that must have signed `action`: the service whose code emits it.

    A door verifies against that role's identities alone. A valid signature from another service has no authority over the
    action.
    """
    match action:
        case (
            "grant_added"
            | "grant_revoked"
            | "project_created"
            | "project_deleted"
            | "project_protected"
            | "project_unprotected"
            | "warehouse_created"
            | "warehouse_updated"
            | "warehouse_activated"
            | "warehouse_deactivated"
            | "warehouse_deleted"
            | "warehouse_protected"
            | "warehouse_unprotected"
            | "policy_set"
            | "policy_deleted"
            | "namespace_created"
            | "namespace_dropped"
            | "table_created"
            | "table_dropped"
            | "table_renamed"
            | "table_registered"
            | "table_deregistered"
            | "table_declared"
            | "table_protected"
            | "table_unprotected"
            | "namespace_protected"
            | "namespace_unprotected"
            | "table_undropped"
            | "namespace_undropped"
            | "table_branch_created"
            | "table_branch_deleted"
            | "table_tag_created"
            | "table_tag_updated"
            | "table_tag_deleted"
            | "erasure_release_scheduled"
            | "principal_deleted"
            | "role_created"
            | "role_updated"
            | "role_deleted"
            | "label_defined"
            | "label_deleted"
            | "table_labelled"
            | "table_unlabelled"
            | "namespace_labelled"
            | "namespace_unlabelled"
            | "table_contract_set"
            | "table_contract_deleted"
        ):
            return "catalog"
        case "table_purged" | "namespace_purged":
            return "maintenance"
        case _:
            assert_never(action)


__all__ = [
    "CONTROL_TOPIC",
    "CatalogControlEvent",
    "ControlAction",
    "ControlObjectType",
    "ControlSigner",
    "ControlUuids",
    "control_signer_role",
]
