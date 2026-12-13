"""Write this package's authorization model into an OpenFGA store, if it is not already there.

[[LH-174]]. `model.fga` is the source of truth for every `can_*` the services derive, and nothing put
it in the store — `openfga-migrate` is the DATABASE migration, and `make fga-test` diffs `model.json`
against `model.fga`, two of three copies. The store was the third, checked by nothing, and fell nine
relations behind: measured 2026-09-18 it defined 26/27/26 on warehouse/namespace/table against the
repo's 30/29/29, so `warehouse#maintainer` could not be written and the tuple-granting hook CrashLooped
on it, wedging the release.

IT LIVES HERE, BESIDE THE MODEL IT WRITES, rather than inline in the chart's hook. The history read is the part that
matters, and it is the one every service shares (`fga_provision.model_history`): an OpenFGA model is immutable and
versioned, so writing unconditionally mints a new id on every upgrade — the store already held 50. The hook speaks to
OpenFGA through the SDK client every service builds (`fga_provision.client_configuration`), presenting the same
projected token, with the SDK's own retries off so the wait below is the one retry layer.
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

#: The store the estate uses, found the way every service finds it: `fga_provision.newest_store`.
STORE_NAME: Final = "lance-catalog"


def model_document() -> dict[str, Any]:
    """The model as the services import it — the same bytes, never a second copy."""
    return json.loads((files("lakehouse.governed.auth") / "model.json").read_text(encoding="utf-8"))


def shape(model: dict[str, Any]) -> dict[str, list[str]]:
    """Each type's relation NAMES — a readable index of a model, never the test of whether to write.

    A drift report reads as "warehouse lacks maintainer" from this, where two canonical strings would
    only say "different". It cannot decide a write: a rule narrowed under an unchanged name —
    ``can_read_data: reader or pass_grants`` to ``reader`` — leaves every name in place, so a name
    comparison reports the store current while the store keeps granting through the removed path.
    """
    return {t["type"]: sorted(t.get("relations") or {}) for t in model.get("type_definitions", [])}


def fga_headers(token_file: str | None) -> dict[str, str]:
    """The ``Authorization`` header carrying this pod's `rask-openfga` token, read now; none without a file ([[XC-077]])."""
    return identity_bearer(token_file) if token_file else {}


class ModelHookSettings(BaseSettings):
    """What the chart's `openfga-model` Job is told: where OpenFGA is, the token it presents, and the store when one is pinned."""

    model_config = SettingsConfigDict(frozen=True)

    api_url: str = Field(alias="FGA_API_URL")
    token_file: str = Field(alias="RASK_FGA_TOKEN_FILE")
    store_id: str = Field(default="", alias="RASK_FGA_STORE_ID")


#: What a store still coming up answers a request with: a refused or reset connection, a timeout, or an answer OpenFGA
#: gave that is not a refusal of the Job's token. A 401 or a 403 is no store coming up, and neither is a token file the
#: Job cannot read (`IdentityTokenUnavailableError`, which is none of these).
_NOT_READY: Final = (ApiException, aiohttp.ClientError, TimeoutError, OSError)

#: How many times the hook asks for the stores, and the seconds between two asks.
_ATTEMPTS: Final = 60
_ATTEMPT_SECONDS: Final = 2

#: The longest one read of the stores or of the history waits for OpenFGA's answer, and the longest the write does.
_READ_TIMEOUT_MILLISECONDS: Final = 30_000
_WRITE_TIMEOUT_MILLISECONDS: Final = 60_000


def _not_ready(exc: BaseException) -> bool:
    """Whether ``exc`` is a store still coming up, which the hook waits out, and not its token refused."""
    return isinstance(exc, _NOT_READY) and not isinstance(exc, UnauthorizedException | ForbiddenException)


async def _stores_named(api: str, *, token_file: str) -> list[Store]:
    """The stores named `STORE_NAME`, asked up to `_ATTEMPTS` times `_ATTEMPT_SECONDS` apart while OpenFGA is not ready.

    The stores of the estate's name, never the first page of every store (`fga_provision.newest_store`).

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
    """The chart's `openfga-model` hook: write this image's model unless the store already holds it.

    Pre-upgrade, so a new image's model exists before its pods resolve it ([[LH-201]]). The store is the
    newest one named `lance-catalog` unless `RASK_FGA_STORE_ID` pins one, and a held body is not written
    again wherever it sits in the history. Nothing to pre-write exits 0 rather than failing the upgrade:
    with no store yet, or OpenFGA unreachable, the catalog writes its image's model when it boots, and a
    failed pre-upgrade hook would refuse the very upgrade that repairs OpenFGA. Every request presents the
    Job's projected `rask-openfga` token from `RASK_FGA_TOKEN_FILE` ([[XC-077]]), which the chart always sets.
    A 401 or 403 exits 1, and a token file the Job cannot read raises: neither is a store still coming up, and
    no later boot repairs either.

    Raises:
        IdentityTokenUnavailableError: The Job's token file cannot be read.
    """
    setup_logging()
    return asyncio.run(_write(ModelHookSettings()))


async def _write(settings: ModelHookSettings) -> int:
    """`main`'s work on its own event loop: find the store, read its history, write the model it lacks."""
    api, token_file = settings.api_url, settings.token_file
    # The store may still be coming up behind the migrate hook, which is the ordering this hook sits in the middle of.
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
