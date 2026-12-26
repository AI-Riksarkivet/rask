"""How a process comes to hold its OpenFGA client: the store, this image's model in it, and the client on both.

`provision` may create the store and write the model, so only the registered bootstrap calls it. `resolve` finds both
and creates neither.
"""

import asyncio
import json
import logging
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager
from typing import Any, Final, Self, cast, override

from lance_namespace import ServiceUnavailableError
from openfga_sdk import ClientConfiguration, OpenFgaClient
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import ForbiddenException, UnauthorizedException
from openfga_sdk.models.authorization_model import AuthorizationModel
from openfga_sdk.models.create_store_request import CreateStoreRequest
from openfga_sdk.models.store import Store
from openfga_sdk.models.write_authorization_model_request import WriteAuthorizationModelRequest
from pydantic import BaseModel, ConfigDict

from lakehouse.governed import fga_model
from lakehouse.governed.fga_resilience import (
    DEFAULT_LIST_DEADLINE_SECONDS,
    DEFAULT_RETRY,
    FAIL_CLOSED,
    ONE_ATTEMPT,
    RetryPolicy,
    expect_list_deadline,
    guarded,
)
from lakehouse.governed.machine_identity import read_identity_token
from lakehouse.process.lifecycle import closed_quietly
from lakehouse.process.own_threads import ThreadSet


log = logging.getLogger(__name__)


DEFAULT_TIMEOUT_SECONDS: Final = 5.0

#: A lock over the store's one-at-a-time work, across every process that may do it. It is entered with the store's name to
#: find or create the store, and with the store's id to migrate its tuples. OpenFGA keeps no store name unique (v1.18.3):
#: two creates of one name at once make two stores, and the grants written to the older one are read by nobody.
#: `contextlib.nullcontext` orders nothing, which is right only for a process that works alone.
type StoreWorkOrder = Callable[[str], AbstractAsyncContextManager[object]]


def _plain(value: object) -> object:
    """An SDK model, or any nesting of them, as plain JSON-able data."""
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        # The SDK renders its Python attribute names (`computed_userset`) unless asked to serialize, and `model.json`
        # holds the wire names (`computedUserset`): without `serialize=True` no two models would ever compare equal.
        try:
            return _plain(to_dict(serialize=True))
        except TypeError:
            return _plain(to_dict())
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


#: The model fields whose presence is the value: `this: {}` is a direct assignment, and `wildcard: {}` is what makes
#: `[user:*]` differ from `[user]`.
_EMPTY_MESSAGES: Final = frozenset({"this", "wildcard"})

#: The model's map fields, whose keys are names an author chose: a relation, a condition, a parameter.
_NAMED_MAPS: Final = frozenset({"conditions", "parameters", "relations"})


def _without_defaults(value: object, *, named: bool = False) -> object:
    """Drop the empty values OpenFGA fills in (`None`, `""`, `{}` and `[]`), except an empty message.

    The store answers a model with defaults the written one did not hold, so the two compare equal only without them. An
    empty value under an `_EMPTY_MESSAGES` key stays: without it a relation widened to `[user:*]` would compare equal and
    never be written. `named` marks the value of a `_NAMED_MAPS` field, so a relation an author called `wildcard` is not
    taken for the field. `0` and `False` stay, since a condition may carry them.
    """
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            stripped = _without_defaults(item, named=not named and key in _NAMED_MAPS)
            if not named and key in _EMPTY_MESSAGES and stripped == {}:
                kept[key] = stripped
                continue
            if stripped is None or stripped == "" or stripped == {} or stripped == []:
                continue
            kept[key] = stripped
        return kept
    if isinstance(value, list):
        return [_without_defaults(item) for item in value]
    return value


#: What a model write carries. The id is left out: the store assigns a new one to every version.
_MODEL_FIELDS: Final = ("schema_version", "type_definitions", "conditions")


def _field(source: object, name: str) -> Any:  # noqa: ANN401 — the SDK's models are untyped
    """One field of a mapping from `model.json` or of an SDK object."""
    return source.get(name) if isinstance(source, dict) else getattr(source, name, None)


def canonical_model(model: object) -> str:
    """The comparable form of an authorization model, from `model.json`'s mapping or the SDK's object.

    A value JSON cannot hold is rendered by its `repr`, so two models that hold one compare as different and the write
    goes ahead: an extra version, never a skipped model edit.
    """
    body = {name: _plain(_field(model, name)) for name in _MODEL_FIELDS}
    return json.dumps(_without_defaults(body), sort_keys=True, separators=(",", ":"), default=repr)


def _relation_bodies(type_definitions: Iterable[object] | None) -> dict[str, str]:
    """Each `type#relation` and its canonical definition: the userset body with the relation's type restrictions."""
    bodies: dict[str, str] = {}
    for definition in type_definitions or ():
        type_name = _field(definition, "type")
        restrictions = _field(_field(definition, "metadata"), "relations") or {}
        for relation, body in (_field(definition, "relations") or {}).items():
            entry = _without_defaults(_plain({"body": body, "metadata": restrictions.get(relation)}))
            bodies[f"{type_name}#{relation}"] = json.dumps(entry, sort_keys=True, separators=(",", ":"), default=repr)
    return bodies


def _body_changes(incoming: dict[str, str], current: dict[str, str]) -> list[str]:
    """Relations in both models whose definition differs, whether widened or narrowed."""
    return sorted(key for key, body in current.items() if key in incoming and incoming[key] != body)


#: The most models OpenFGA v1.18.3 serves in one page.
MODEL_PAGE_SIZE: Final = 100
#: A longer history is refused: read as "absent", it would make a writer write.
MODEL_MAX_PAGES: Final = 400


class ModelHistoryTooLongError(Exception):
    """The store's model history runs past `MODEL_MAX_PAGES`, so whether it holds a model is unknown.

    Not an outage: `resolve` waits an outage out, and waiting does not shorten a history.
    """


#: How long a booting service waits for its store and its image's model before it fails closed. The pod's startup probe
#: must allow this and the lifespan's other steps, of which the secret store's login alone may take two minutes.
RESOLVE_DEADLINE_SECONDS: Final = 120.0


class OpenFgaCredentialRefusedError(ServiceUnavailableError):
    """OpenFGA answered 401 or 403 to this pod's credential.

    No retry or wait mends that, so it ends the boot whatever the service's `on_failure`: a pod that served on would report
    Ready while every governed door refused.
    """


class OpenFgaModelAbsentError(ServiceUnavailableError):
    """The store, or the model this image carries, was still absent when `resolve` stopped waiting.

    The message says what the last look found: no store of the name, no model equal to this image's, or no answer.
    """


def credential_refused(exc: BaseException) -> bool:
    """Whether `exc`, or anything in its cause chain, is OpenFGA refusing the credential (401 or 403)."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, (UnauthorizedException, ForbiddenException, OpenFgaCredentialRefusedError)):
            return True
        seen = seen.__cause__
    return False


class _ProjectedToken(CredentialConfiguration):
    """The pod's projected ServiceAccount token, read again for every request the SDK sends.

    The kubelet rotates the file, so a copy taken once would stop authenticating at the first rotation. An unreadable file
    raises `IdentityTokenUnavailableError`, and the request is not sent.
    """

    def __init__(self, token_file: str) -> None:
        super().__init__()
        self._token_file = token_file

    @property
    @override
    def api_token(self) -> str:
        return read_identity_token(self._token_file)

    @api_token.setter
    @override
    def api_token(self, value: str | None) -> None:
        """Refused: a token set here would be a copy, which the first rotation makes stale."""
        raise AttributeError(f"the OpenFGA token is read from {self._token_file} on every request and cannot be set")


def client_configuration(
    api_url: str,
    *,
    token_file: str | None,
    store_id: str | None = None,
    authorization_model_id: str | None = None,
    timeout_millisec: int | None = None,
    retry_params: RetryParams | None = None,
) -> ClientConfiguration:
    """The configuration of an OpenFGA client that presents the token in `token_file`.

    `None` sends no `Authorization` header, which an OpenFGA with authentication on answers 401. The SDK reads the token
    once while it builds, so an unreadable file fails here.
    """
    credentials = Credentials(method="api_token", configuration=_ProjectedToken(token_file)) if token_file else None
    return ClientConfiguration(
        api_url=api_url,
        credentials=credentials,
        store_id=store_id,
        authorization_model_id=authorization_model_id,
        timeout_millisec=timeout_millisec,
        retry_params=retry_params,
    )


def newest_store[S: (Store, dict[str, Any])](stores: Iterable[S], name: str) -> S | None:
    """The newest store named `name`, which is the one the estate uses.

    List the stores with OpenFGA's `name` filter. Unfiltered, a listing is 50 a page with the oldest first, and the first
    page may not hold the store.
    """
    named = [store for store in stores if _field(store, "name") == name]
    return max(named, key=lambda store: _field(store, "created_at")) if named else None


class ModelHistory[M: (AuthorizationModel, dict[str, Any])](BaseModel):
    """A store's models read against one body: its newest model, and the newest one carrying that body.

    `carrying` older than `newest` is no failure: another image wrote since, and each service checks against the model its
    own image carries.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    newest: M | None = None
    carrying: M | None = None

    @property
    def held_below_newest(self) -> bool:
        return self.carrying is not None and str(_field(self.carrying, "id")) != str(_field(self.newest, "id"))

    def read(self, models: Iterable[M], wanted: str) -> Self:
        """This history extended by the next page, newest first; `wanted` is the body's canonical form."""
        newest, carrying = self.newest, self.carrying
        for model in models:
            newest = model if newest is None else newest
            if carrying is None and canonical_model(model) == wanted:
                carrying = model
        return self.model_copy(update={"newest": newest, "carrying": carrying})


async def model_history(
    client: OpenFgaClient,
    desired: object,
    *,
    known_newest: str | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> ModelHistory[AuthorizationModel]:
    """The store's models read against `desired`, newest first, stopping at the first match.

    Args:
        client: A client on the store.
        desired: The model whose body is looked for.
        known_newest: The newest model id an earlier read scanned past. Models are listed newest first, so paging stops
            there and a second read costs one page.
        retry: How a failed read is retried.

    Raises:
        ServiceUnavailableError: The history could not be read, which says nothing about whether the model is there.
        ModelHistoryTooLongError: The history runs past `MODEL_MAX_PAGES`.
    """
    wanted = canonical_model(desired)

    async def _do_read() -> ModelHistory[AuthorizationModel]:
        history, token = ModelHistory[AuthorizationModel](), ""
        for _ in range(MODEL_MAX_PAGES):
            options: dict[str, int | str | dict[str, int | str]] = {"page_size": MODEL_PAGE_SIZE}
            if token:
                options["continuation_token"] = token
            response = await client.read_authorization_models(options=options)
            page = list(response.authorization_models or [])
            ids = [str(_field(model, "id")) for model in page]
            reached = known_newest in ids
            history = history.read(page[: ids.index(known_newest)] if reached else page, wanted)
            token = response.continuation_token or ""
            if history.carrying is not None or reached or not token:
                return history
        raise ModelHistoryTooLongError(f"the store's model history exceeded {MODEL_MAX_PAGES} pages; refusing to read it as absent")

    return await guarded(
        client,
        _do_read,
        event="openfga_read_model_unavailable",
        retry=retry,
    )


async def _named_newest(client: OpenFgaClient, store_name: str) -> Store | None:
    """The newest store named `store_name`."""
    listing = await client.list_stores(options={"name": store_name})
    return newest_store(cast("list[Store]", listing.stores or []), store_name)  # the SDK's answers are untyped


async def _created_once(api_url: str, *, token_file: str | None, store_name: str) -> tuple[str, bool]:
    """The id of the newest store named `store_name`, created when there is none, and whether it was created here.

    The create is sent once. The SDK's own retries would send it again after a 502 or 504 whose create had committed, and
    make a second store of the name. A create that fails is followed by one more listing: a store found there is the one
    the lost answer named, and with none found the create's own error is raised.
    """
    configuration = client_configuration(api_url, token_file=token_file, retry_params=RetryParams(max_retry=0))
    async with OpenFgaClient(configuration) as client:
        existing = await _named_newest(client, store_name)
        if existing is not None:
            return str(existing.id), False
        try:
            created = await client.create_store(CreateStoreRequest(name=store_name))
        except FAIL_CLOSED:
            landed = await _named_newest(client, store_name)
            if landed is None:
                raise
            log.warning("openfga_store_create_answer_lost", extra={"store_name": store_name, "store_id": str(landed.id)})
            return str(landed.id), True
        return str(created.id), True


async def provision(
    api_url: str,
    *,
    token_file: str | None,
    threads: ThreadSet,
    store_work: StoreWorkOrder,
    store_name: str = "lance-catalog",
    store_id: str | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> tuple[str, str]:
    """Ensure the store exists and holds this image's model, and answer the store's id and the model's.

    Safe to call at every boot: a store of the name is reused, since tuples written to another store grant nothing, and
    the model is written only when the store has never held its body. The body written may be narrower than the store's
    newest: each service checks against the model of its own image, so it governs only pods of this one.

    Args:
        api_url: OpenFGA's address.
        token_file: The pod's projected token for OpenFGA.
        threads: Where the image's model file is read.
        store_work: The lock the listing and the create run under, shared by every process that may create the store.
        store_name: The store to find or create when `store_id` names none.
        store_id: A store used as it is; none is created.
        retry: How a failed read of the model history is retried.
    """
    model = await threads.run(fga_model.load_model)
    store_is_new = False
    if store_id is None:
        async with store_work(store_name):
            store_id, store_is_new = await _created_once(api_url, token_file=token_file, store_name=store_name)
    async with OpenFgaClient(client_configuration(api_url, token_file=token_file, store_id=store_id)) as client:
        history = ModelHistory[AuthorizationModel]() if store_is_new else await model_history(client, model, retry=retry)
        if history.carrying is not None:
            # Every write makes a new immutable version, so writing a body the store holds only grows its history.
            carrying_id = str(history.carrying.id)
            if history.held_below_newest and history.newest is not None:
                log.info("openfga_model_held_below_newest", extra={"store_id": store_id, "model_id": carrying_id, "newest_model_id": str(history.newest.id)})
            else:
                log.info("openfga_model_unchanged", extra={"store_id": store_id, "model_id": carrying_id})
            return store_id, carrying_id
        current = history.newest
        changed = _body_changes(_relation_bodies(model["type_definitions"]), _relation_bodies(current.type_definitions)) if current is not None else []
        written = await client.write_authorization_model(
            WriteAuthorizationModelRequest(
                schema_version=model["schema_version"],
                type_definitions=model["type_definitions"],
                # Relations name conditions, and OpenFGA refuses a model that leaves one of them out (400).
                conditions=model.get("conditions"),
            )
        )
    written_id = str(written.authorization_model_id)
    log.info(
        "openfga_model_written",
        extra={"store_id": store_id, "model_id": written_id, "changed": changed[:20], "changed_count": len(changed)},
    )
    return store_id, written_id


async def resolve(
    api_url: str,
    *,
    token_file: str | None,
    threads: ThreadSet,
    store_name: str = "lance-catalog",
    store_id: str | None = None,
    deadline_seconds: float = RESOLVE_DEADLINE_SECONDS,
    poll_seconds: float = 5.0,
) -> tuple[str, str]:
    """Find the existing store, by name unless `store_id` names it, and the model this image carries. Creates neither.

    The model is the newest one whose body equals the bundled `model.json`. The store's newest model may be another
    image's, in which a relation this one reasons about is missing or means something else. On a first install the store,
    the model or OpenFGA itself may be missing for a while, so each is waited for, `poll_seconds` apart.

    Raises:
        OpenFgaCredentialRefusedError: OpenFGA refused this pod's credential, which no wait mends.
        OpenFgaModelAbsentError: At the deadline the store or the model was still absent, or OpenFGA did not answer.
    """
    model = await threads.run(fga_model.load_model)
    loop = asyncio.get_running_loop()
    started = loop.time()
    known_newest: str | None = None
    while True:
        transport_error: BaseException | None = None
        try:
            looked = await _looked_up(api_url, store_name, model, store_id=store_id, token_file=token_file, known_newest=known_newest)
            if not isinstance(looked, _NotYet):
                return looked
            absent, known_newest = OpenFgaModelAbsentError(looked.reason), looked.known_newest
        except (*FAIL_CLOSED, ServiceUnavailableError) as exc:
            if credential_refused(exc):
                raise OpenFgaCredentialRefusedError(f"OpenFGA at {api_url} refused this pod's credential (token file {token_file!r})") from exc
            absent, transport_error = OpenFgaModelAbsentError(f"OpenFGA at {api_url} is not answering: {exc}"), exc
        if loop.time() - started + poll_seconds > deadline_seconds:
            raise absent from transport_error
        await asyncio.sleep(poll_seconds)


class _NotYet(BaseModel):
    """One look that found the store or the model absent: why, and the newest model id it scanned past."""

    model_config = ConfigDict(frozen=True)

    reason: str
    known_newest: str | None


async def _looked_up(
    api_url: str, store_name: str, model: dict[str, Any], *, store_id: str | None, token_file: str | None, known_newest: str | None
) -> tuple[str, str] | _NotYet:
    """The ids of the store and of its model whose body is `model`, from one look, or why not yet."""
    found = store_id or await _named_store_id(api_url, store_name, token_file=token_file)
    if found is None:
        return _NotYet(reason=f"OpenFGA at {api_url} holds no store named {store_name!r}", known_newest=known_newest)
    async with OpenFgaClient(client_configuration(api_url, token_file=token_file, store_id=found)) as client:
        history = await model_history(client, model, known_newest=known_newest, retry=ONE_ATTEMPT)
    if history.carrying is not None:
        return found, str(history.carrying.id)
    if history.newest is not None:
        known_newest = str(_field(history.newest, "id"))
    return _NotYet(reason=f"store {found} at {api_url} holds no model carrying this image's model.json", known_newest=known_newest)


async def _named_store_id(api_url: str, store_name: str, *, token_file: str | None) -> str | None:
    """The id of the newest store named `store_name`."""
    async with OpenFgaClient(client_configuration(api_url, token_file=token_file)) as client:
        found = await _named_newest(client, store_name)
    return None if found is None else str(found.id)


def make_client(
    api_url: str,
    store_id: str,
    model_id: str,
    *,
    token_file: str | None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    list_deadline_seconds: float = DEFAULT_LIST_DEADLINE_SECONDS,
) -> OpenFgaClient:
    """An OpenFGA client pinned to a store and a model, whose every request ends within `timeout_seconds`.

    `list_deadline_seconds` is the deadline this OpenFGA runs its listings with. The SDK's own retries are off:
    `fga_resilience` retries each call, and the two would multiply.
    """
    client = OpenFgaClient(
        client_configuration(
            api_url,
            token_file=token_file,
            store_id=store_id,
            authorization_model_id=model_id,
            timeout_millisec=int(timeout_seconds * 1000),
            retry_params=RetryParams(max_retry=0),
        )
    )
    expect_list_deadline(client, list_deadline_seconds)
    return client


async def dispose(app: object) -> None:
    """Close the OpenFGA client on `app.state.fga`, if there is one.

    A failed close is logged and never raised, so the rest of the shutdown runs.
    """
    held = getattr(getattr(app, "state", None), "fga", None)
    if held is not None:
        await closed_quietly(held.close)


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MODEL_MAX_PAGES",
    "MODEL_PAGE_SIZE",
    "RESOLVE_DEADLINE_SECONDS",
    "ModelHistory",
    "ModelHistoryTooLongError",
    "OpenFgaCredentialRefusedError",
    "OpenFgaModelAbsentError",
    "StoreWorkOrder",
    "canonical_model",
    "client_configuration",
    "credential_refused",
    "dispose",
    "make_client",
    "model_history",
    "newest_store",
    "provision",
    "resolve",
]
