"""What maintenance asks the catalog for: a credential for one table, and the changes only the catalog may write.

A pass deletes a table's files under the credential the catalog vends for that table. Any other answer stops the
dataset: maintenance's own session reaches the whole estate, so signing with it would bypass the catalog's refusal.
"""

import logging
from functools import cache
from time import monotonic
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import quote

import httpx
from lance_namespace.errors import ErrorCode
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lakehouse.governed import fga_reads
from lakehouse.governed.machine_identity import IdentityTokenUnavailableError, identity_bearer
from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.maintenance_doors import (
    CleanupDisarmed,
    CloneEndingEntry,
    CloneEndingFinishResponse,
    CloneEndingsResponse,
    GhostRevokeRequest,
    GhostRevokeResponse,
    GrantCensusResponse,
    LinkRebuildRequest,
    LinkRebuildResponse,
    TenancyRebuildRequest,
    TenancyRebuildResponse,
    TrashEndRequest,
    TrashEndResponse,
    TrashRefusalRequest,
    TrashRefusalResponse,
    TrashReleaseResponse,
)
from lakehouse.records.trash import TrashKind
from lakehouse.storage.options import StorageOptions


if TYPE_CHECKING:
    from maintenance.core.config import MaintenanceCatalogDoor, MaintenanceSettings, MaintenanceStore


logger = logging.getLogger(__name__)

#: How long a door is waited for, so one slow answer does not hold up the datasets behind it.
_TIMEOUT_SECONDS = 10.0
#: How long past the catalog's request deadline a door whose work grows with the estate is waited for, so the catalog's
#: own answer at its deadline (503, code 17) arrives before this side gives up.
_PAST_THE_CATALOGS_DEADLINE_S = 5.0

#: The 404 codes that say the table or namespace is absent. On a 404, code 13 is a malformed request and 0 a path no door
#: serves.
_ABSENT: Final = frozenset({ErrorCode.NAMESPACE_NOT_FOUND, ErrorCode.TABLE_NOT_FOUND})


class MaintenanceDenied(RuntimeError):
    """The catalog refused: this identity may not do this, or not on the object as it stands."""


class VendingNotDirect(MaintenanceDenied):
    """This deployment has no catalog door to ask, or the door vends no direct credential.

    Every table gets the same answer, so it is not counted against one.
    """


class MaintenanceUnauthenticated(MaintenanceDenied):
    """A door answered 401, or this pod's own token could not be read.

    Every table gets the same answer, so it is not counted against one.
    """


class GovernedElsewhere(MaintenanceDenied):
    """The catalog vended a credential for a location that does not hold the dataset.

    The table was renamed or registered again after maintenance read where it lives. The table itself is healthy, so this
    is not counted against it.
    """


class VendUndecided(RuntimeError):
    """A catalog door could not be asked or decided nothing: unreachable, a 5xx, a 429, or a body that is no answer.

    The next pass asks again. It never permits signing with maintenance's own session: a catalog that cannot read what it
    must judge also answers 5xx.
    """


class UnsendableRequest(ValueError):
    """Maintenance built a request the door's own request model refuses, so nothing was sent."""


class TableNotGoverned(RuntimeError):
    """A catalog door answered 404: it knows no table, namespace or trash record by this id.

    With authorization on, the catalog judges the grant before it looks for the table, so an id that never held a grant
    is answered 403 (`MaintenanceDenied`).
    """


def denial_remedy(*, asked_for: str, identity: str) -> str:
    """The sentence a 403 about a table ends with: the grant is missing or the table is, which look the same from here."""
    return (
        f"Either {identity!r} holds no can_maintain on table:{asked_for}, or no such table is registered "
        f"and this dataset is ungoverned — the catalog answers both the same way, because its authorization "
        f"gate runs before existence resolution. Check that the id names a TABLE before granting on it."
    )


def reclaim_denial_remedy(*, identity: str) -> str:
    """The sentence a 403 at a trash or clone-endings door ends with."""
    return (
        f"{identity!r} holds no can_reclaim_trash on the estate root: the catalog's declaration grants "
        f"maintenance's ServiceAccount the reclaimer role (lance.fgaEstateRoles); check that {identity!r} is this pod's "
        "service-account subject."
    )


def reconcile_denial_remedy(*, identity: str) -> str:
    """The sentence a 403 at a grant door ends with."""
    return (
        f"{identity!r} holds no can_reconcile_grants on the estate root: the catalog's declaration grants "
        f"maintenance's ServiceAccount the reconciler role (lance.fgaEstateRoles); check that {identity!r} is this pod's "
        "service-account subject."
    )


def unauthenticated_remedy(*, asked_for: str, identity: str) -> str:
    """The sentence a 401 carries: what was asked about, and which credential to repair."""
    return (
        f"the catalog did not accept the service credential of {identity!r} when asked about {asked_for} (401) — this is "
        f"maintenance's own identity, not the table: check its projected rask-catalog token (audience rask-catalog, "
        f"signed by the catalog's RASK_SA_ISSUER) and that {identity!r} is this pod's service-account subject."
    )


def service_headers(settings: MaintenanceCatalogDoor) -> dict[str, str]:
    """The `Authorization` header carrying this pod's service-account token.

    The file is read on every call: the kubelet rewrites the token at about 515 s of its 600 s lifetime (measured).

    Raises:
        MaintenanceUnauthenticated: The file cannot be read or is empty.
    """
    try:
        return identity_bearer(settings.catalog_identity_token_file)
    except IdentityTokenUnavailableError as exc:
        raise MaintenanceUnauthenticated(f"maintenance cannot present its catalog credential: {exc}") from exc


def _problem(response: httpx.Response) -> tuple[int | None, str]:
    """The `code` and `detail` of a problem answer; the head of the body stands in for a missing detail."""
    try:
        body = response.json()
    except ValueError:
        return None, response.text[:200]
    if not isinstance(body, dict):
        return None, response.text[:200]
    code, detail = body.get("code"), body.get("detail")
    return (code if isinstance(code, int) else None), (str(detail) if detail is not None else response.text[:200])


def table_not_governed(response: httpx.Response, *, asked_for: str) -> TableNotGoverned | None:
    """`TableNotGoverned` when `response` is a 404 naming the table or namespace absent; `None` for any other answer."""
    if response.status_code != 404:
        return None
    code, detail = _problem(response)
    if code is None or code not in _ABSENT:
        return None
    return TableNotGoverned(f"the catalog answered 404 {ErrorCode(code).name} (code {code}) for {asked_for}: {detail}")


def table_in_invalid_state(response: httpx.Response, *, asked_for: str) -> MaintenanceDenied | None:
    """`MaintenanceDenied` when `response` is a 409 `InvalidTableState` (code 19); `None` for any other answer."""
    if response.status_code != 409:
        return None
    code, detail = _problem(response)
    if code != ErrorCode.INVALID_TABLE_STATE:
        return None
    return MaintenanceDenied(f"the catalog refused {asked_for} as in an invalid state (409 code {code}): {detail}")


class Vended(BaseModel):
    """The credential the catalog vended, and where it says the table lives."""

    model_config = ConfigDict(frozen=True)

    storage_options: StorageOptions
    #: `None` when the door named none.
    location: str | None


def _maintain_vend(table_id: str, settings: MaintenanceCatalogDoor) -> Vended:
    return _vended_from(_answered(settings, _maintain_door(table_id, settings)), asked_for=table_id)


def _handed_over(vended: Vended, *, uri: str, table_id: str, settings: MaintenanceStore) -> StorageOptions:
    """`vended`'s options for the dataset at `uri`, once it is shown to cover it."""
    _refuse_a_credential_that_does_not_cover(uri=uri, table_id=table_id, location=vended.location)
    logger.info("write credential SCOPED for %s — this pass is signed by a table-scoped credential", table_id)
    return _at_own_store(vended.storage_options, settings)


#: How long one pass reuses a vend for the table's other datasets. The shortest session the catalog vends lasts 900 s, so a
#: reused one has nearly all of its life left.
VEND_REUSE_SECONDS: Final = 30.0


class _HeldVend(BaseModel):
    vended: Vended
    #: When the answer arrived, on this process's monotonic clock.
    answered_at: float


class PassVends(BaseModel):
    """The credentials one table's pass was vended, by table; one covers the table and all its branches."""

    held: dict[str, _HeldVend] = Field(default_factory=dict)

    def write_options_for(self, uri: str, settings: MaintenanceSettings, *, table_id: str) -> StorageOptions:
        """The storage options that sign what the pass deletes from the dataset at `uri`.

        Args:
            uri: The dataset: the table, or one of its branches.
            settings: Where the catalog's doors and maintenance's store are.
            table_id: The table the catalog's `__manifest` names the dataset as, or whose branch it is.

        Raises:
            VendingNotDirect: There is no door to ask, or it vends no direct credential.
            MaintenanceDenied: The door refused, or its credential does not cover `uri` (`GovernedElsewhere`).
            TableNotGoverned: The catalog knows no such table or namespace.
            VendUndecided: The door could not be asked or decided nothing; the next pass asks again.
        """
        kept = self.held.get(table_id)
        if kept is None or monotonic() - kept.answered_at >= VEND_REUSE_SECONDS:
            kept = _HeldVend(vended=_maintain_vend(table_id, settings), answered_at=monotonic())
            self.held[table_id] = kept
        return _handed_over(kept.vended, uri=uri, table_id=table_id, settings=settings)


def _at_own_store(options: StorageOptions, settings: MaintenanceStore) -> StorageOptions:
    """The vended credential at maintenance's own store address, under its own store timeouts.

    The address in a vend is the one clients outside the cluster use. A vend that names none is for AWS and keeps AWS's
    own address.
    """
    bounded = options.with_options(settings.store_timeouts.storage_options())
    if options.endpoint is None:
        return bounded
    return bounded.with_endpoint(settings.s3_endpoint)


def _refuse_a_credential_that_does_not_cover(*, uri: str, table_id: str, location: str | None) -> None:
    """Refuse a credential whose `location` does not hold the dataset at `uri`.

    A rename or a new registration after maintenance read the `__manifest` can leave `table_id` naming another table's
    location, and the door answers 200 for it. A branch lies beneath its table's location, so holding it is enough. Both
    are compared decoded: the catalog percent-encodes non-ASCII characters and `uri` does not.

    Raises:
        VendUndecided: The vend names no location, so it cannot be checked.
        GovernedElsewhere: `location` does not hold `uri`.
    """
    if location is None:
        raise VendUndecided(f"the vend for {table_id!r} names no location, so its credential cannot be checked against {uri}")
    governed, holding = decoded_path(location), decoded_path(uri)
    if holding == governed or holding.startswith(f"{governed}/"):
        return
    raise GovernedElsewhere(
        f"the dataset at {uri} was named {table_id!r} by the catalog's __manifest, which the catalog now governs at {location} — "
        "the two name different locations, so a pass here would be signed for one table and land in another's. The next pass "
        "reads the manifest again."
    )


class _VendedCredentials(BaseModel):
    """The `credentials` of the door's answer: the flat map Lance takes."""

    #: A validation error must not echo the values, which hold the secret.
    model_config = ConfigDict(hide_input_in_errors=True)

    storage_options: dict[str, str]


class _VendAnswer(BaseModel):
    """The fields of a vend door's 2xx body that maintenance reads."""

    model_config = ConfigDict(hide_input_in_errors=True)

    mode: str
    credentials: _VendedCredentials | None = None
    location: str | None = None


class Door(BaseModel):
    """One request to one of the catalog's doors, and the words its refusal is reported in."""

    model_config = ConfigDict(frozen=True)

    method: Literal["GET", "POST", "DELETE"] = "POST"
    path: str
    params: dict[str, str] = Field(default_factory=dict)
    body: BaseModel | None = None
    #: What the door hands over, as a refusal names it: `a write credential`, `a reclaim session`.
    answer: str
    #: What it is asked about, as a refusal names it: a table id, or a trash record's `<kind>:<uuid>`.
    asked_for: str
    #: How many seconds its answer is waited for.
    wait_s: float = Field(default=_TIMEOUT_SECONDS, gt=0)
    #: The sentence a 403 there ends with.
    denial: str


def reclaim_options_for(kind: TrashKind, uuid: str, settings: MaintenanceSettings) -> StorageOptions:
    """The credential that lists and deletes the trashed table's bytes, at its location and in its data directories.

    Raises:
        VendingNotDirect: There is no door to ask, or it vends no direct credential.
        MaintenanceDenied: This identity may not reclaim trash (403), or the record is not due, names no bytes, or names a
            place that is not the table's (409 code 19, noted on the record).
        TableNotGoverned: No trash record holds the uuid.
        VendUndecided: The door could not be asked or decided nothing; the next audit asks again.
    """
    door = _trash_door(kind, uuid, settings, act="/credentials", answer="a reclaim session")
    return _at_own_store(_vended_from(_answered(settings, door), asked_for=door.asked_for).storage_options, settings)


def release_trash(kind: TrashKind, uuid: str, settings: MaintenanceCatalogDoor) -> TrashReleaseResponse:
    """Have the catalog revoke a trashed object's grants, tell each person who lost one, and mark its record released.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not reclaim trash (403); or, each a 409 code 19, the record is not due or a
            live object holds the uuid again (noted on the record), or the catalog still owes an event about the object
            (not noted, a wait).
        TableNotGoverned: No trash record holds the uuid.
        VendUndecided: The door could not be asked or decided nothing.
    """
    door = _trash_door(kind, uuid, settings, act="/release", answer="a release")
    return _parsed(_answered(settings, door), TrashReleaseResponse, asked_for=door.asked_for)


def end_trash(kind: TrashKind, uuid: str, settings: MaintenanceCatalogDoor, *, event: dict[str, Any]) -> TrashEndResponse:
    """Have the catalog end a trash record whose bytes are gone, and publish the signed `event` with it.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not reclaim trash (403), or the record's place still holds bytes or is not
            the table's (409 code 19, noted on the record).
        TableNotGoverned: No trash record holds the uuid.
        VendUndecided: The door could not be asked or decided nothing.
    """
    door = _trash_door(kind, uuid, settings, act="", answer="the end of the record", method="DELETE", body=TrashEndRequest(event=event))
    return _parsed(_answered(settings, door), TrashEndResponse, asked_for=door.asked_for)


def note_trash_refusal(kind: TrashKind, uuid: str, settings: MaintenanceCatalogDoor, *, reason: str) -> int | None:
    """Have the catalog note why maintenance refused a trash record, and return how often the record has been refused.

    A `reason` longer than the note takes is cut in the middle.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: The door refused (403).
        UnsendableRequest: `reason` is empty; nothing is sent.
        TableNotGoverned: No trash record holds the uuid.
        VendUndecided: The door could not be asked or decided nothing.
    """
    answer = "a note of its refusal"
    try:
        body = TrashRefusalRequest(reason=_as_note(reason))
    except ValidationError as exc:
        raise _not_a_request(exc, answer=answer, asked_for=f"{kind}:{uuid}") from exc
    door = _trash_door(kind, uuid, settings, act="/refusals", answer=answer, body=body)
    return _parsed(_answered(settings, door), TrashRefusalResponse, asked_for=door.asked_for).attempts


#: The most characters the catalog's note of a refusal takes.
_NOTE_TAKES: Final = int(TrashRefusalRequest.model_json_schema()["properties"]["reason"]["maxLength"])


def _as_note(reason: str) -> str:
    """`reason` cut to what a note takes, keeping its head and its tail, since the cause may stand at either end."""
    if len(reason) <= _NOTE_TAKES:
        return reason
    mark = f" [{len(reason)} characters, cut here to {_NOTE_TAKES}] "
    tail = (_NOTE_TAKES - len(mark)) // 2
    head = _NOTE_TAKES - len(mark) - tail
    return f"{reason[:head]}{mark}{reason[len(reason) - tail :]}"


def disarm_cleanup(table_id: str, settings: MaintenanceCatalogDoor, *, branch: str | None) -> CleanupDisarmed:
    """Have the catalog remove every `lance.auto_cleanup.*` key from `branch` of the table; `None` is main.

    The catalog commits it, because the credential maintenance is vended can delete files but write none.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not maintain the table (403), or the table changed meanwhile (409).
        TableNotGoverned: The catalog names the table absent.
        VendUndecided: The door could not be asked or decided nothing.
    """
    door = _disarm_door(table_id, settings, params={"branch": branch} if branch else {})
    return _parsed(_answered(settings, door), CleanupDisarmed, asked_for=door.asked_for)


def list_clone_endings(settings: MaintenanceCatalogDoor) -> list[CloneEndingEntry]:
    """The clones that ended with their tags still on the tables they were cloned from, oldest first.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not reclaim trash (403).
        VendUndecided: The door could not be asked or decided nothing.
    """
    door = _clone_endings_door(settings, act="", answer="the clones' endings", method="GET")
    return _parsed(_answered(settings, door), CloneEndingsResponse, asked_for=door.asked_for).endings


def finish_clone_ending(ending: CloneEndingEntry, settings: MaintenanceCatalogDoor) -> CloneEndingFinishResponse:
    """Have the catalog remove an ended clone's tags from its source tables, free its location, and drop the record.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not reclaim trash (403), or the ending is too young, is being finished, has
            changed, or its clone still stands (409).
        TableNotGoverned: The ending was finished since it was listed.
        VendUndecided: The door could not be asked or decided nothing.
    """
    door = _clone_endings_door(settings, act=f"/{_segment(ending.digest)}/{_segment(ending.filing)}/finish", answer="the finish of a clone's ending")
    return _parsed(_answered(settings, door), CloneEndingFinishResponse, asked_for=door.asked_for)


def _past_the_catalogs_deadline(settings: MaintenanceCatalogDoor) -> float:
    """How many seconds a door whose work grows with the estate is waited for."""
    return settings.catalog_request_deadline_s + _PAST_THE_CATALOGS_DEADLINE_S


def grant_census(settings: MaintenanceCatalogDoor) -> fga_reads.GrantCensus | None:
    """The estate's grants counted by object; `None` with authorization off.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not reconcile grants (403).
        VendUndecided: The door could not be asked or decided nothing.
    """
    door = _grants_door(settings, act="/census", answer="a grant census", method="GET", wait_s=_past_the_catalogs_deadline(settings))
    answer = _parsed(_answered(settings, door), GrantCensusResponse, asked_for=door.asked_for)
    if not answer.enabled:
        return None
    tenanted = None if answer.tenanted_warehouses is None else set(answer.tenanted_warehouses)
    return fga_reads.GrantCensus(counts_by_type=answer.counts_by_type, tenanted_warehouses=tenanted, parents=answer.parents, named_by=answer.named_by)


def revoke_ghosts(settings: MaintenanceCatalogDoor, objects: list[str], *, limit: int) -> GhostRevokeResponse:
    """Have the catalog revoke every grant on each of `objects` that names nothing in its registries.

    It judges each again, and ends at most `limit` objects in all, counting those beneath a namespace.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not reconcile grants (403).
        UnsendableRequest: `objects` is empty or longer than one request takes; nothing is sent.
        VendUndecided: The door could not be asked or decided nothing.
    """
    answer = "a ghost's revoke"
    try:
        body = GhostRevokeRequest(objects=objects, limit=limit)
    except ValidationError as exc:
        raise _not_a_request(exc, answer=answer, asked_for=_ESTATE_GRANTS) from exc
    door = _grants_door(settings, act="/ghosts/revoke", answer=answer, body=body, wait_s=_past_the_catalogs_deadline(settings))
    return _parsed(_answered(settings, door), GhostRevokeResponse, asked_for=door.asked_for)


def rebuild_tenancy(settings: MaintenanceCatalogDoor, warehouses: list[str]) -> TenancyRebuildResponse:
    """Have the catalog write the missing grant that places each of `warehouses` in the project its record names.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not reconcile grants (403).
        UnsendableRequest: `warehouses` is empty or longer than one request takes; nothing is sent.
        VendUndecided: The door could not be asked or decided nothing.
    """
    answer = "a tenancy rebuild"
    try:
        body = TenancyRebuildRequest(warehouses=warehouses)
    except ValidationError as exc:
        raise _not_a_request(exc, answer=answer, asked_for=_ESTATE_GRANTS) from exc
    door = _grants_door(settings, act="/tenancy/rebuild", answer=answer, body=body)
    return _parsed(_answered(settings, door), TenancyRebuildResponse, asked_for=door.asked_for)


def rebuild_links(settings: MaintenanceCatalogDoor, objects: list[str]) -> LinkRebuildResponse:
    """Have the catalog write the missing link between each of `objects` and its container. It judges each again.

    Raises:
        VendingNotDirect: No catalog door is configured.
        MaintenanceDenied: This identity may not reconcile grants (403).
        UnsendableRequest: `objects` is empty or longer than one request takes; nothing is sent.
        VendUndecided: The door could not be asked or decided nothing.
    """
    answer = "a link rebuild"
    try:
        body = LinkRebuildRequest(objects=objects)
    except ValidationError as exc:
        raise _not_a_request(exc, answer=answer, asked_for=_ESTATE_GRANTS) from exc
    door = _grants_door(settings, act="/links/rebuild", answer=answer, body=body, wait_s=_past_the_catalogs_deadline(settings))
    return _parsed(_answered(settings, door), LinkRebuildResponse, asked_for=door.asked_for)


#: What a grant door is asked about, as a refusal names it.
_ESTATE_GRANTS: Final = "the estate's grants"


def _segment(text: str) -> str:
    """`text` escaped as one segment of a door's path.

    A name may hold `?`, `#`, `%` and spaces. Sent bare, `?` and `#` would end the path and `%41` would be read as another
    name. `$` joins the names of an id and stays as it is.
    """
    return quote(text, safe="$")


def _maintain_door(table_id: str, settings: MaintenanceCatalogDoor) -> Door:
    """The door that vends the `maintain` tier for `table_id`, the one tier that may delete a table's files.

    `tier` goes in the query: sent in a body it is ignored, and the door vends a read credential with a 200.
    """
    return Door(
        path=f"/management/v1/table/{_segment(table_id)}/credentials",
        params={"tier": "maintain"},
        answer="a write credential",
        asked_for=table_id,
        denial=denial_remedy(asked_for=table_id, identity=settings.catalog_service_identity),
    )


def _disarm_door(table_id: str, settings: MaintenanceCatalogDoor, *, params: dict[str, str]) -> Door:
    return Door(
        path=f"/management/v1/table/{_segment(table_id)}/maintenance/disarm",
        params=params,
        answer="a disarm of its commit-path cleanup",
        asked_for=table_id,
        denial=denial_remedy(asked_for=table_id, identity=settings.catalog_service_identity),
    )


def _trash_door(
    kind: TrashKind,
    uuid: str,
    settings: MaintenanceCatalogDoor,
    *,
    act: str,
    answer: str,
    method: Literal["POST", "DELETE"] = "POST",
    body: TrashRefusalRequest | TrashEndRequest | None = None,
) -> Door:
    return Door(
        method=method,
        path=f"/management/v1/trash/{kind}/{_segment(uuid)}{act}",
        body=body,
        answer=answer,
        asked_for=f"{kind}:{uuid}",
        denial=reclaim_denial_remedy(identity=settings.catalog_service_identity),
    )


def _clone_endings_door(settings: MaintenanceCatalogDoor, *, act: str, answer: str, method: Literal["GET", "POST"] = "POST") -> Door:
    return Door(
        method=method,
        path=f"/management/v1/clone-endings{act}",
        answer=answer,
        asked_for="the clones' endings",
        denial=reclaim_denial_remedy(identity=settings.catalog_service_identity),
    )


def _grants_door(
    settings: MaintenanceCatalogDoor,
    *,
    act: str,
    answer: str,
    method: Literal["GET", "POST"] = "POST",
    body: GhostRevokeRequest | LinkRebuildRequest | TenancyRebuildRequest | None = None,
    wait_s: float = _TIMEOUT_SECONDS,
) -> Door:
    return Door(
        method=method,
        path=f"/management/v1/grants{act}",
        body=body,
        answer=answer,
        asked_for=_ESTATE_GRANTS,
        wait_s=wait_s,
        denial=reconcile_denial_remedy(identity=settings.catalog_service_identity),
    )


@cache
def door_client() -> httpx.Client:
    """The one client this process asks the catalog with; `close_door_client` closes it.

    It carries no identity: each request reads the pod's token anew.
    """
    return httpx.Client(timeout=_TIMEOUT_SECONDS)


def close_door_client() -> None:
    """Close the client if one was built; a later request builds another."""
    if door_client.cache_info().currsize:
        door_client().close()
        door_client.cache_clear()


def _answered(settings: MaintenanceCatalogDoor, door: Door) -> httpx.Response:
    """The door's 2xx answer to a request made as this pod.

    Raises:
        VendingNotDirect: No catalog door is configured, or none is served at the path.
        MaintenanceUnauthenticated: This pod's token cannot be read, so nothing is sent; or the door answered 401.
        MaintenanceDenied: The door refused.
        TableNotGoverned: What the door was asked about is absent.
        VendUndecided: The door could not be asked or decided nothing.
    """
    if not settings.catalog_url:
        raise VendingNotDirect(f"no catalog door is configured (MAINTENANCE_CATALOG_URL is empty), so {door.answer} for {door.asked_for} cannot be asked for")
    headers = service_headers(settings)
    try:
        response = door_client().request(
            door.method, f"{settings.catalog_url.rstrip('/')}{door.path}", params=door.params, json=_sent(door.body), headers=headers, timeout=door.wait_s
        )
    except httpx.HTTPError as exc:
        raise VendUndecided(f"the catalog's door could not be asked for {door.answer} for {door.asked_for}: {exc}") from exc
    if (refusal := _refusal_of(response, door, identity=settings.catalog_service_identity)) is not None:
        raise refusal
    return response


def _sent(body: BaseModel | None) -> dict[str, Any] | None:
    return None if body is None else body.model_dump(mode="json")


def _not_a_request(exc: ValidationError, *, answer: str, asked_for: str) -> UnsendableRequest:
    """The error for a request the door would answer 400, naming each field and why but never its value."""
    why = "; ".join(f"{'.'.join(str(part) for part in problem['loc'])}: {problem['msg']}" for problem in exc.errors(include_url=False, include_input=False))
    return UnsendableRequest(f"the catalog's door takes no such request for {answer} for {asked_for} ({why}), so none was sent")


def _refusal_of(response: httpx.Response, door: Door, *, identity: str) -> MaintenanceDenied | TableNotGoverned | VendUndecided | None:
    """The error a non-2xx answer stands for; `None` for a 2xx."""
    if response.is_success:
        return None
    if response.status_code == 401:
        return MaintenanceUnauthenticated(f"no {door.answer} given: {unauthenticated_remedy(asked_for=door.asked_for, identity=identity)}")
    if response.status_code == 403:
        return MaintenanceDenied(f"the catalog REFUSED {door.answer} for {door.asked_for} (403) — this pass is not authorized. {door.denial}")
    if (absent := table_not_governed(response, asked_for=door.asked_for)) is not None:
        return absent
    code, detail = _problem(response)
    if response.status_code == 404:
        return VendingNotDirect(f"the catalog serves no door for {door.answer} for {door.asked_for} (404, code {code}): {detail}")
    if (invalid := table_in_invalid_state(response, asked_for=door.asked_for)) is not None:
        return invalid
    if response.status_code >= 500 or response.status_code == 429:
        return VendUndecided(f"the catalog could not decide {door.answer} for {door.asked_for} ({response.status_code}): {detail}")
    return MaintenanceDenied(f"the catalog refused {door.answer} for {door.asked_for} ({response.status_code}, code {code}): {detail}")


def _parsed[AnswerT: BaseModel](response: httpx.Response, model: type[AnswerT], *, asked_for: str) -> AnswerT:
    """The door's 2xx body as `model`.

    Raises:
        VendUndecided: The body is not the answer the door gives.
    """
    try:
        return model.model_validate_json(response.content)
    except ValidationError as exc:
        raise VendUndecided(f"the catalog answered for {asked_for} with a body that is no {model.__name__} answer") from exc


def _vended_from(response: httpx.Response, *, asked_for: str) -> Vended:
    """The credential a 2xx answer vends.

    Raises:
        VendingNotDirect: The answer's mode is not `direct`.
        VendUndecided: The body names no whole key pair. Used as it is, it would leave Lance to sign with whatever
            credential the process finds.
    """
    answer = _parsed(response, _VendAnswer, asked_for=asked_for)
    if answer.mode != "direct":
        raise VendingNotDirect(f"the catalog vends no direct credential for {asked_for} (mode {answer.mode!r}), so maintenance has nothing to sign with")
    if answer.credentials is None:
        raise VendUndecided(f"the catalog's direct vend for {asked_for} carries no credentials")
    try:
        storage_options = StorageOptions.from_flat(answer.credentials.storage_options)
    except ValueError as exc:
        raise VendUndecided(f"the catalog's vend for {asked_for} names a credential that cannot be signed with: {exc}") from exc
    if storage_options.key_pair is None:
        raise VendUndecided(f"the catalog's vend for {asked_for} names no key pair to sign with")
    return Vended(storage_options=storage_options, location=answer.location or None)
