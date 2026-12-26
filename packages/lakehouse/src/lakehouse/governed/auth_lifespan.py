"""The OIDC verifiers and the FGA client a governed service holds on `app.state`, built once in its lifespan.

A build that fails leaves its attribute `None`, and the governed doors then answer 503; it never falls back to a checker
that allows. Both defaults are the cautious ones: a service that names no `model_role` publishes no model.
"""

import logging
from collections.abc import Sequence
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict

from lakehouse.governed import fga_provision, idp_identity, machine_identity, oidc
from lakehouse.governed.auth import tuple_migrations
from lakehouse.process.health import Dependency
from lakehouse.process.lifecycle import closed_quietly


if TYPE_CHECKING:
    from fastapi import FastAPI
    from openfga_sdk import OpenFgaClient

    from lakehouse.governed.settings import FgaSettings, GovernedAuthSettings, OidcProvider
    from lakehouse.process.own_threads import ThreadSet
    from lakehouse.process.supervision import Supervisor


log = logging.getLogger(__name__)


class Reader(BaseModel):
    """Find the store the estate uses and the model this image carries, creating neither."""

    model_config = ConfigDict(frozen=True)


class Publisher(BaseModel):
    """Create the store if there is none, write this image's model to it, and migrate the store's tuples.

    One service of the estate is the publisher: whoever writes the model decides what everyone may do.
    """

    model_config = ConfigDict(frozen=True)

    #: The lock this publisher's processes share, so that they create one store and one of them runs each migration.
    store_work: fga_provision.StoreWorkOrder
    #: The OpenFGA user the release's former lineage service ran as (`tuple_migrations.MigrationInputs`), or `None`
    #: where the publisher cannot name it.
    lineage_account: str | None = None


#: What a service does with the authorization model: publish the one its image carries, or resolve it.
type ModelRole = Reader | Publisher

READER: Final = Reader()

#: How long an issuer's discovery document and key set are served before they are fetched again, in the background
#: (`lakehouse.governed.oidc`): a key the issuer drops stops verifying within this. A request never waits on it.
KEYS_REFRESH_SECONDS: Final = 300
#: The clock skew a token's ``exp`` and ``nbf`` are read with: every second of it is a second an expired token still
#: signs in.
CLOCK_SKEW_SECONDS: Final = 60


class BootFailure(StrEnum):
    """What a failure to build a verifier or the authorization client does to the service's boot."""

    #: The error ends the boot, so the pod crash-loops where an operator watches.
    CRASH = "crash"
    #: The failure is logged, the attribute stays `None`, and the governed doors answer 503.
    SERVE_UNAVAILABLE = "serve_unavailable"


def _pinned_client(settings: FgaSettings, store_id: str, model_id: str) -> OpenFgaClient:
    return fga_provision.make_client(
        settings.fga_api_url,
        store_id,
        model_id,
        token_file=settings.fga_token_file,
        timeout_seconds=settings.fga_timeout_seconds,
        list_deadline_seconds=settings.fga_list_deadline_seconds,
    )


async def _published(settings: FgaSettings, *, service: str, threads: ThreadSet, publisher: Publisher) -> OpenFgaClient:
    """A client on the store and this image's model, the store's tuples migrated to that model first.

    The migrations run before the client is returned, so the pod serves only once its tuples have the shape its model
    reads. One that fails ends the build with the client closed.
    """
    store_id, model_id = await fga_provision.provision(  # noqa: TID251 — the estate's one publisher of the model
        settings.fga_api_url,
        token_file=settings.fga_token_file,
        threads=threads,
        store_id=settings.fga_store_id,
        store_work=publisher.store_work,
    )
    log.info("openfga_provisioned", extra={"service": service, "store_id": store_id, "model_id": model_id})
    client = _pinned_client(settings, store_id, model_id)
    inputs = tuple_migrations.MigrationInputs(root=settings.fga_root_object, lineage_account=publisher.lineage_account)
    try:
        async with publisher.store_work(store_id):
            await tuple_migrations.migrate(client, inputs, service=service, store_id=store_id)
    except BaseException:
        await closed_quietly(client.close)
        raise
    return client


async def build_fga_client(
    settings: FgaSettings,
    *,
    service: str,
    threads: ThreadSet,
    model_role: ModelRole = READER,
    on_failure: BootFailure = BootFailure.SERVE_UNAVAILABLE,
) -> OpenFgaClient | None:
    """The FGA client for this service, or `None` when FGA is off or, under `SERVE_UNAVAILABLE`, the build failed.

    The service checks against the model its own image carries, so a model change takes effect with the image that ships
    it. The caller closes the client (`fga_provision.dispose`).

    Args:
        settings: OpenFGA's address, the token file and, where the store is pinned, its id.
        service: The caller's name in the log lines.
        threads: Where the image's model file is read.
        model_role: Whether this service publishes the model or only finds it.
        on_failure: What a failed build does to the boot.

    Raises:
        OpenFgaCredentialRefusedError: OpenFGA refused this pod's credential, whatever `on_failure` says: the pod must not
            report Ready while every governed door refuses.
    """
    if not settings.fga_enabled:
        return None
    try:
        if isinstance(model_role, Publisher):
            client = await _published(settings, service=service, threads=threads, publisher=model_role)
        else:
            store_id, model_id = await fga_provision.resolve(
                settings.fga_api_url, token_file=settings.fga_token_file, threads=threads, store_id=settings.fga_store_id
            )
            log.info("openfga_resolved_by_name", extra={"service": service, "store_id": store_id, "model_id": model_id})
            client = _pinned_client(settings, store_id, model_id)
        log.info("openfga_client_ready", extra={"service": service, "api_url": settings.fga_api_url})
    except fga_provision.OpenFgaModelAbsentError as exc:
        # Never provision here: a service that only reads must not decide what everyone may do.
        if on_failure is BootFailure.CRASH:
            raise
        log.warning("openfga_unpinned", extra={"service": service, "reason": f"{exc}; governed routes report unavailable"})
        return None
    except Exception as exc:
        if fga_provision.credential_refused(exc) and not isinstance(exc, fga_provision.OpenFgaCredentialRefusedError):
            raise fga_provision.OpenFgaCredentialRefusedError(f"{service}: OpenFGA refused this pod's credential") from exc
        if on_failure is BootFailure.CRASH or fga_provision.credential_refused(exc):
            raise
        log.exception("openfga_client_failed", extra={"service": service})
        return None
    return client


async def attach_auth(
    app: FastAPI,
    settings: GovernedAuthSettings,
    *,
    service: str,
    loops: Supervisor,
    model_role: ModelRole = READER,
    on_failure: BootFailure = BootFailure.SERVE_UNAVAILABLE,
) -> None:
    """Put `app.state.oidc`, `app.state.sa_oidc` and `app.state.fga` in place, each `None` when it is not configured.

    Call it from a lifespan, before yielding. Each verifier's keys are fetched here and then again on a loop of `loops`,
    so a request reads keys already held, and an identity provider's outage serves the last good ones.
    """
    # Reset first: a verifier an earlier lifespan of the same app left behind would read as configured.
    app.state.oidc = None
    app.state.sa_oidc = None
    app.state.fga = None
    providers = settings.oidc_person_providers
    if settings.oidc_enabled and providers:
        try:
            await _attach_person_verifier(app, settings, providers=providers, service=service, loops=loops)
        except Exception:
            if on_failure is BootFailure.CRASH:
                raise
            log.exception("oidc_verifier_build_failed", extra={"service": service})

    try:
        await _attach_service_account_verifier(app, settings, service=service, loops=loops)
    except Exception:
        if on_failure is BootFailure.CRASH:
            raise
        log.exception("service_account_verifier_build_failed", extra={"service": service})

    app.state.fga = await build_fga_client(settings, service=service, threads=loops.threads, model_role=model_role, on_failure=on_failure)


def person_verifier(settings: GovernedAuthSettings, providers: Sequence[OidcProvider], audience: str) -> idp_identity.IdpVerifier:
    """The verifier of a person's token for `audience` from any of `providers`; it does no I/O until first used."""
    return idp_identity.IdpVerifier(
        oidc.OIDCVerifier(
            [provider.issuer for provider in providers],
            audience,
            KEYS_REFRESH_SECONDS,
            leeway=CLOCK_SKEW_SECONDS,
            allow_insecure=settings.oidc_allow_insecure,
            # Behind a reverse proxy the keys are fetched in-cluster while the tokens carry the public issuer.
            discovery_overrides={provider.issuer: url for provider in providers if (url := provider.discovery_url)} or None,
        ),
        providers,
    )


async def _attach_person_verifier(app: FastAPI, settings: GovernedAuthSettings, *, providers: Sequence[OidcProvider], service: str, loops: Supervisor) -> None:
    """Put `app.state.oidc` in place over `providers` when an audience is set, its keys kept fresh on `loops`."""
    audience = settings.oidc_audience
    if not audience:
        return
    app.state.oidc = person_verifier(settings, providers, audience)
    # The constructor dials nobody. Fetching every issuer's keys now puts a wrong issuer or an unreachable one in the log
    # at boot, with the URL that failed.
    failures = await loops.threads.run(app.state.oidc.refresh)
    loops.keep("oidc-keys", partial(app.state.oidc.refresh_forever, loops.threads))
    if failures:
        # Not fatal, and never readiness: one outage of the provider would take every governed pod out of its Service.
        for issuer, reason in failures:
            log.error("oidc_issuer_unusable", extra={"service": service, "issuer": issuer, "reason": reason})
    else:
        log.info("oidc_verifier_ready", extra={"service": service, "issuers": [provider.issuer for provider in providers]})


async def _attach_service_account_verifier(app: FastAPI, settings: GovernedAuthSettings, *, service: str, loops: Supervisor) -> None:
    """Put `app.state.sa_oidc` in place for the configured ServiceAccount issuer, its keys kept fresh on `loops`."""
    sa_issuer, sa_audience = settings.sa_issuer, settings.sa_audience
    if not (sa_issuer and sa_audience):
        return
    app.state.sa_oidc = machine_identity.ServiceAccountVerifier(
        sa_issuer,
        sa_audience,
        cache_ttl=KEYS_REFRESH_SECONDS,
        leeway=CLOCK_SKEW_SECONDS,
        fetch_token_file=settings.sa_fetch_token_file,
        ca_file=settings.sa_ca_file,
        max_lifetime=settings.sa_max_token_seconds,
    )
    # Fetched at boot, reported and never fatal, as the person verifier's keys are.
    failures = await loops.threads.run(app.state.sa_oidc.refresh)
    loops.keep("service-account-keys", partial(app.state.sa_oidc.refresh_forever, loops.threads))
    for issuer, reason in failures:
        log.error("service_account_issuer_unusable", extra={"service": service, "issuer": issuer, "reason": reason})
    if not failures:
        log.info("service_account_verifier_ready", extra={"service": service, "issuer": sa_issuer})


def openfga_dependency(app: FastAPI, *, required: bool) -> list[Dependency]:
    """OpenFGA, read through the client this process holds, or nothing when it holds none."""
    fga = getattr(app.state, "fga", None)
    return [Dependency(name="openfga", read=fga.get_store, required=required)] if fga is not None else []


__all__ = [
    "READER",
    "BootFailure",
    "ModelRole",
    "Publisher",
    "Reader",
    "attach_auth",
    "build_fga_client",
    "openfga_dependency",
    "person_verifier",
]
