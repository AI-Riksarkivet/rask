"""The chart's `openfga-model` hook: write this image's authorization model into the OpenFGA store, unless it is held.

It runs before an upgrade, so a new image's model exists before its pods look for it. The store's whole model history is
read first: OpenFGA models are immutable, and an unconditional write would add one on every upgrade.
"""

import asyncio
import json
import logging
from importlib.resources import files
from typing import Any, Final

import aiohttp
from openfga_sdk import OpenFgaClient
from openfga_sdk.configuration import RetryParams
from openfga_sdk.exceptions import ApiException, ForbiddenException, UnauthorizedException
from openfga_sdk.models.store import Store
from openfga_sdk.models.write_authorization_model_request import WriteAuthorizationModelRequest
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_fixed

from lakehouse.governed.fga_provision import client_configuration, model_history, newest_store
from lakehouse.governed.fga_resilience import ONE_ATTEMPT
from lakehouse.governed.machine_identity import identity_bearer
from lakehouse.process.log_handler import setup_logging


log = logging.getLogger(__name__)

#: The name of the store the estate uses.
STORE_NAME: Final = "lance-catalog"


def model_document() -> dict[str, Any]:
    """The model this package ships, as the services load it."""
    return json.loads((files("lakehouse.governed.auth") / "model.json").read_text(encoding="utf-8"))


def shape(model: dict[str, Any]) -> dict[str, list[str]]:
    """Each type's relation names, for a readable report.

    Never decide a write from it: a rule narrowed under an unchanged name leaves every name in place, and the store would
    go on granting through the removed path.
    """
    return {t["type"]: sorted(t.get("relations") or {}) for t in model.get("type_definitions", [])}


def fga_headers(token_file: str | None) -> dict[str, str]:
    """The `Authorization` header carrying this pod's `rask-openfga` token, read now; none without a file."""
    return identity_bearer(token_file) if token_file else {}


class ModelHookSettings(BaseSettings):
    """Where OpenFGA is, the token the Job presents, and the store when one is pinned."""

    model_config = SettingsConfigDict(frozen=True)

    api_url: str = Field(alias="FGA_API_URL")
    token_file: str = Field(alias="RASK_FGA_TOKEN_FILE")
    store_id: str = Field(default="", alias="RASK_FGA_STORE_ID")


#: What a request to an OpenFGA still coming up ends in.
_NOT_READY: Final = (ApiException, aiohttp.ClientError, TimeoutError, OSError)

#: How many times the hook asks for the stores, and the seconds between two asks.
_ATTEMPTS: Final = 60
_ATTEMPT_SECONDS: Final = 2

#: The longest wait for the answer to one read, and to the write.
_READ_TIMEOUT_MILLISECONDS: Final = 30_000
_WRITE_TIMEOUT_MILLISECONDS: Final = 60_000


def _not_ready(exc: BaseException) -> bool:
    """Whether `exc` is an OpenFGA still coming up. A refused token (401, 403) is not: waiting does not repair it."""
    return isinstance(exc, _NOT_READY) and not isinstance(exc, UnauthorizedException | ForbiddenException)


async def _stores_named(api: str, *, token_file: str) -> list[Store]:
    """The stores named `STORE_NAME`, asked for again while OpenFGA is not ready.

    Raises:
        UnauthorizedException: OpenFGA refused the Job's token (401), at once.
        ForbiddenException: OpenFGA refused the Job's token (403), at once.
        IdentityTokenUnavailableError: The Job's token file cannot be read.
    """
    configuration = client_configuration(api, token_file=token_file, timeout_millisec=_READ_TIMEOUT_MILLISECONDS, retry_params=RetryParams(max_retry=0))
    waiting = AsyncRetrying(retry=retry_if_exception(_not_ready), stop=stop_after_attempt(_ATTEMPTS), wait=wait_fixed(_ATTEMPT_SECONDS), reraise=True)
    async with OpenFgaClient(configuration) as client:
        listing = await waiting(client.list_stores, options={"name": STORE_NAME})
    return list(listing.stores or [])


def main() -> int:
    """Write this image's model unless the store already holds it anywhere in its history.

    With no store yet, or OpenFGA unreachable, it exits 0: the catalog writes the model at its own boot, and a failed hook
    would refuse the very upgrade that repairs OpenFGA. A refused token exits 1, since no later boot repairs that.

    Raises:
        IdentityTokenUnavailableError: The Job's token file cannot be read.
    """
    setup_logging()
    return asyncio.run(_write(ModelHookSettings()))


async def _write(settings: ModelHookSettings) -> int:
    """`main`'s work: find the store, read its history, write the model it lacks."""
    api, token_file = settings.api_url, settings.token_file
    try:
        stores = await _stores_named(api, token_file=token_file)
    except (UnauthorizedException, ForbiddenException) as exc:
        log.error("openfga_model_hook_token_refused", extra={"api": api, "token_file": token_file, "status": exc.status})
        return 1
    except _NOT_READY as exc:
        log.warning("openfga_model_hook_openfga_unreachable", extra={"api": api, "error": str(exc)})
        return 0

    named = newest_store(stores, STORE_NAME)
    store = settings.store_id or (str(named.id) if named else "")
    if not store:
        log.info("openfga_model_hook_no_store", extra={"api": api})
        return 0

    desired = model_document()
    desired.pop("id", None)
    reading = client_configuration(
        api, token_file=token_file, store_id=store, timeout_millisec=_READ_TIMEOUT_MILLISECONDS, retry_params=RetryParams(max_retry=0)
    )
    async with OpenFgaClient(reading) as client:
        held = await model_history(client, desired, retry=ONE_ATTEMPT)
    if held.carrying is not None:
        log.info(
            "openfga_model_hook_model_already_held",
            extra={"store": store, "model": str(held.carrying.id), "types": len(shape(desired)), "below_newest": held.held_below_newest},
        )
        return 0
    writing = client_configuration(
        api, token_file=token_file, store_id=store, timeout_millisec=_WRITE_TIMEOUT_MILLISECONDS, retry_params=RetryParams(max_retry=0)
    )
    async with OpenFgaClient(writing) as client:
        written = await client.write_authorization_model(
            WriteAuthorizationModelRequest(
                schema_version=desired["schema_version"], type_definitions=desired["type_definitions"], conditions=desired.get("conditions")
            )
        )
    log.info("openfga_model_hook_model_written", extra={"store": store, "model": written.authorization_model_id})
    return 0


if __name__ == "__main__":  # pragma: no cover - the container entrypoint
    raise SystemExit(main())


__all__ = [
    "STORE_NAME",
    "ModelHookSettings",
    "fga_headers",
    "main",
    "model_document",
    "shape",
]
