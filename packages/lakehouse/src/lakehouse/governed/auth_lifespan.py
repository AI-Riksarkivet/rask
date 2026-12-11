"""Build the OIDC verifier and the FGA client onto `app.state`, once, for any governed service.

WHY THIS EXISTS. Every service with a door carried its own ~30-line copy of this block — twelve doors,
two mechanisms — and a duplicated bootstrap is one a fix cannot travel through. The estate has paid for
that twice in the same shape: the ING-02 blocking-verify fix landed on the ingest copy of a duplicated
auth function and never reached the other copies, and split-horizon discovery was written into five
copies and omitted from the sixth, where every service-to-service test passed anyway because the
service-token path returns before the verifier is touched.

THE POSTURES ARE PARAMETERS, and that is what makes the collapse honest rather than lossy. The copies
were not stylistic variants; they encoded three decisions, and a single-posture helper is why ten of
them survived the first extraction:

  * **`model_role`** (`ModelRole`) — whether this service may CREATE the store and PUBLISH the authorization model.
    **`READER` by default, and the default is the control.** A `Publisher` carries the order its processes do the
    store's one-at-a-time work in (`store_work`, `fga_provision.StoreWorkOrder`) and cannot be built without one:
    OpenFGA keeps no store name unique, so publishers booting at once with no order between them mint a store each
    (measured 2026-12-11 on the pinned v1.18.3, 2 and 3 provisions at once left 2 and 3 stores) and every grant written
    to all but the newest is read by no one. The catalog passes the advisory lock on its own database
    (`catalog.services.row_locks.store_work`); `contextlib.nullcontext` is the order of a publisher that runs alone,
    named on purpose. The same order, keyed by the store's id, holds the store's tuple migrations to one publisher at a
    time (`lakehouse.governed.auth.tuple_migrations`). A `READER` creates nothing, migrates nothing and carries no
    order. `fga_provision.provision` writes a model the store does not hold and OpenFGA mints a new immutable id per
    write, so every publisher grows the history and an older image that publishes adds its older body; one publisher
    keeps that to the catalog.
    Every service checks against the model its own image carries (`fga_provision.resolve`, [[LH-201]]).
    Measured live 2026-09-09: 1,256 models in the store, the oldest carrying no `pass_grants`,
    `managed_access` or `maintainer`, and three services running images whose vendored `model.fga` had
    no `maintainer` rung at all.
    Pinned by `packages/lakehouse/tests/test_attach_auth_postures.py::test_the_default_posture_resolves_when_unpinned`,
    and the TID251 banned-api entry on `lakehouse.governed.fga_provision.provision` keeps the call at one site.
    A data writer that minted a store and wrote an authorization model would become the source of truth for everyone
    else's permissions, so every service but the catalog resolves read-only and fails closed against an estate that
    has not been bootstrapped. Reading which store exists is not authoring one, which is the distinction
    `fga_provision.resolve` exists for.
  * **`on_failure`** (`BootFailure`) — whether a failed build takes the pod down. `catalog`
    wraps neither construction in a `try` and therefore crashes on boot; that is deliberate and it is
    the only signal an operator watches. Defaulting them into the swallowing posture would convert a
    CrashLoopBackOff into a fleet of pods serving 503, which looks healthy from every angle.

WHAT IT GUARANTEES otherwise, and both halves are load-bearing:

  * **A non-fatal failure to BUILD is logged and leaves the attribute UNSET.** The dependency then
    finds nothing on `app.state` and answers 503. Falling back to a permissive checker would turn a
    broken authorization layer into an OPEN one — a far worse failure, and a silent one.
  * **Nothing is built at import.** `OIDCVerifier` fetches discovery, so constructing one at module
    scope would put a network round-trip on the import path of every service and every test.

Both postures default to the cautious value (`READER`, `BootFailure.SERVE_UNAVAILABLE`): a caller that names
neither publishes no model, and a build of its that fails leaves the governed doors answering 503 rather than open.
"""

import logging
from collections.abc import Sequence
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict

from lakehouse.governed import fga_provision
from lakehouse.governed.auth import tuple_migrations
from lakehouse.process.health import Dependency
from lakehouse.process.lifecycle import closed_quietly


if TYPE_CHECKING:
    from fastapi import FastAPI
    from openfga_sdk import OpenFgaClient

    from lakehouse.governed.idp_identity import IdpVerifier
    from lakehouse.governed.settings import FgaSettings, GovernedAuthSettings, OidcProvider
    from lakehouse.process.own_threads import ThreadSet
    from lakehouse.process.supervision import Supervisor


log = logging.getLogger(__name__)


class Reader(BaseModel):
    """Find the store the estate uses and the model this image carries, creating neither."""

    model_config = ConfigDict(frozen=True)


class Publisher(BaseModel):
    """Publish this image's model to the store, the catalog alone.

    It creates the store when none exists, writes the model this image carries, and brings the store's tuples to it.
    """

    model_config = ConfigDict(frozen=True)

    #: The order every process of this publisher does the store's one-at-a-time work in: they create one store between
    #: them, and one of them runs each tuple migration.
    store_work: fga_provision.StoreWorkOrder
    #: The OpenFGA user the release's former lineage service ran as (`tuple_migrations.MigrationInputs`), or `None`
    #: where the publisher cannot name it.
    lineage_account: str | None = None


#: What a service does with the authorization model: publish the one its image carries, or resolve it.
type ModelRole = Reader | Publisher

READER: Final = Reader()


class BootFailure(StrEnum):
    """What a failure to build a verifier or the authorization client does to the service's boot."""

    #: The error ends the boot, so the pod crash-loops where an operator watches.
    CRASH = "crash"
    #: The failure is logged, the attribute is left unset, and the governed doors answer 503.
    SERVE_UNAVAILABLE = "serve_unavailable"


def _pinned_client(settings: FgaSettings, store_id: str, model_id: str) -> OpenFgaClient:
    """The client every check of this service goes through, pinned to ``store_id`` and the model ``model_id``."""
    return fga_provision.make_client(settings.fga_api_url, store_id, model_id, token_file=settings.fga_token_file, timeout_seconds=settings.fga_timeout_seconds)


async def _published(settings: FgaSettings, *, service: str, threads: ThreadSet, publisher: Publisher) -> OpenFgaClient:
    """The store found or created, this image's model in it, and the store's tuples brought to that model, as a client.

    The tuple migrations run on the client the service then checks with, pinned to the model just published, under the
    publisher's order keyed by the store's id, so the processes that publish to one store run each migration once
    between them (`tuple_migrations.migrate`). They run before the client is returned, so the pod serves only once its
    store's tuples have the shape its model reads, and a migration that fails ends the build with the client closed.
    """
    store_id, model_id = await fga_provision.provision(  # noqa: TID251 — the estate's one publisher of the model
        settings.fga_api_url,
        token_file=settings.fga_token_file,
        threads=threads,
        store_id=settings.fga_store_id,
        store_work=publisher.store_work,
    )
    # Structured, not a printf: `openfga_provisioned` is a documented INFO audit-tier event
    # (`lakehouse.process.log_handler`), and its fields are what the audit reads.
    log.info("openfga_provisioned", extra={"service": service, "store_id": store_id, "model_id": model_id})
    client = _pinned_client(settings, store_id, model_id)
    inputs = tuple_migrations.MigrationInputs(root=settings.fga_root_object, lineage_account=publisher.lineage_account)
    try:
        # The order's lock is held on a transaction left idle across the OpenFGA calls; a replica that waits it out
        # ends its boot and restarts, and the migrations are right without it (`row_locks.alone`).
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
    """The FGA client for this service, or `None` when it is off or could not be built.

    It returns the client rather than assigning it, because one caller builds its client outside a FastAPI
    lifespan: the catalog's warehouse-grant backfill holds the client for its own run and closes it.

    `READER` takes the read-only half: `fga_provision.resolve` finds the store the estate already uses and the model
    this image carries, and can never create either. When either is still absent at its deadline it raises
    `fga_provision.OpenFgaModelAbsentError`: a `SERVE_UNAVAILABLE` caller logs `openfga_unpinned` with the cause, builds no
    client and its gate answers 503; a `CRASH` caller lets the error end its boot, because it reads a missing client as
    "authorization off".

    A `Publisher` creates the store when none of its name exists, inside the order it carries, so the processes that share
    it create one store between them (`fga_provision.StoreWorkOrder`), and runs the store's tuple migrations before it
    returns the client (`lakehouse.governed.auth.tuple_migrations`). Disposal belongs to the caller's lifespan:
    `lakehouse.governed.fga_provision.dispose`.
    ``threads`` are the process's own, which the image's model is read on.
    """
    if not settings.fga_enabled:
        return None
    try:
        # THE MODEL IS NEVER A SETTING: every service checks against the model its own image carries, found in the store
        # by its body ([[LH-201]]), so a `model.fga` edit takes effect with the image that ships it. A store id may be
        # named (a per-cluster id, never a committed default); the model's id is read from that store.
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
        # Fails CLOSED, and never by provisioning: the service that noticed must not be the one that decides
        # what everyone is allowed to do. A `CRASH` caller lets it end the boot rather than serve with no checker
        # behind its doors.
        if on_failure is BootFailure.CRASH:
            raise
        log.warning("openfga_unpinned", extra={"service": service, "reason": f"{exc}; governed routes report unavailable"})
        return None
    except Exception as exc:
        # A refused credential is raised whatever `on_failure` says: the pod must not report Ready with every
        # governed door failing closed ([[XC-077]], `fga_provision.OpenFgaCredentialRefusedError`).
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
    """Put `app.state.oidc`, `app.state.sa_oidc` and `app.state.fga` in place when configured, and None otherwise.

    Each verifier's keys are fetched here and then again on a loop of ``loops`` (`OIDCVerifier.refresh_forever`), so a
    request reads keys already held and an identity-provider outage serves the last good ones.

    Call from a lifespan, before yielding. `service` names the caller in the log lines, which is the
    only thing that differed between the copies this replaces. See the module docstring for what
    `model_role` and `on_failure` select and which services need which.

    All three start at None, so the doors read this lifespan's settings and nothing an earlier lifespan of the same
    app object built: a producer door reads a lingering `sa_oidc` as "a verifier is configured" and refuses the
    acknowledged-open caller (measured 2026-10-12, CI's serial `ms-test` lane, where one suite's lifespan with a
    service-account issuer preceded another's without).
    """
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


def person_verifier(settings: GovernedAuthSettings, providers: Sequence[OidcProvider], audience: str) -> IdpVerifier:
    """The verifier of a person's token for ``audience`` over the issuers ``providers`` names. It performs no I/O until
    it verifies a token or is warmed.

    A caller is the principal its issuer's naming rule reads from the verified token ([[XC-214]], ADR 0208), so one
    verifier over every issuer is wrapped with each issuer's rule rather than handed to the doors on its own.
    """
    from lakehouse.governed import idp_identity, oidc

    return idp_identity.IdpVerifier(
        oidc.OIDCVerifier(
            [provider.issuer for provider in providers],
            audience,
            settings.oidc_cache_ttl,
            leeway=settings.oidc_leeway,
            allow_insecure=settings.oidc_allow_insecure,
            # Split-horizon (reverse-proxied IdP): fetch discovery/JWKS in-cluster while tokens
            # keep the public issuer string. The omission of this argument at ONE of six doors
            # broke every signed-in ingest; it is centralized here so there is no sixth door.
            discovery_overrides={provider.issuer: url for provider in providers if (url := provider.discovery_url)} or None,
        ),
        providers,
    )


async def _attach_person_verifier(app: FastAPI, settings: GovernedAuthSettings, *, providers: Sequence[OidcProvider], service: str, loops: Supervisor) -> None:
    """Put ``app.state.oidc`` in place over the person issuers ``providers`` names when an audience is set, keys kept fresh."""
    audience = settings.oidc_audience
    if not audience:
        return
    app.state.oidc = person_verifier(settings, providers, audience)
    # PROVED, not asserted. The constructor above performs no I/O, so until this call the
    # log line "verifier ready" said only that a Python object existed. `warm` resolves every
    # configured issuer, which puts a wrong issuer, a wrong split-horizon override or an
    # unreachable IdP in this pod's log AT BOOT with the URL that failed — instead of in a
    # user's failed request minutes later.
    #
    # OFF THE EVENT LOOP: `refresh` performs bounded but blocking HTTP, and this runs inside the
    # lifespan of an async app. Awaiting it inline would stall the worker.
    failures = await loops.threads.run(app.state.oidc.refresh)
    loops.keep("oidc-keys", partial(app.state.oidc.refresh_forever, loops.threads))
    if failures:
        # NOT FATAL, and never readiness. Gating startup or `/readyz` on a downstream IdP
        # turns one blip into every governed pod leaving its Service endpoints at once —
        # worse than the 503 the door answers on its own. The pod serves and says what is
        # wrong; an operator reads this line.
        for issuer, reason in failures:
            log.error("oidc_issuer_unusable", extra={"service": service, "issuer": issuer, "reason": reason})
    else:
        log.info("oidc_verifier_ready", extra={"service": service, "issuers": [provider.issuer for provider in providers]})


async def _attach_service_account_verifier(app: FastAPI, settings: GovernedAuthSettings, *, service: str, loops: Supervisor) -> None:
    """Put ``app.state.sa_oidc`` in place for the configured service-account issuer, if any, its keys kept fresh on ``loops``."""
    sa_issuer, sa_audience = settings.sa_issuer, settings.sa_audience
    if not (sa_issuer and sa_audience):
        return
    from lakehouse.governed import machine_identity

    app.state.sa_oidc = machine_identity.ServiceAccountVerifier(
        sa_issuer,
        sa_audience,
        cache_ttl=settings.oidc_cache_ttl,
        leeway=settings.oidc_leeway,
        fetch_token_file=settings.sa_fetch_token_file,
        ca_file=settings.sa_ca_file,
        max_lifetime=settings.sa_max_token_seconds,
    )
    # Proved at boot, off the loop, reported and never fatal: the Dex verifier's reasons above.
    failures = await loops.threads.run(app.state.sa_oidc.refresh)
    loops.keep("service-account-keys", partial(app.state.sa_oidc.refresh_forever, loops.threads))
    for issuer, reason in failures:
        log.error("service_account_issuer_unusable", extra={"service": service, "issuer": issuer, "reason": reason})
    if not failures:
        log.info("service_account_verifier_ready", extra={"service": service, "issuer": sa_issuer})


def openfga_dependency(app: FastAPI, *, required: bool) -> list[Dependency]:
    """OpenFGA, read under the client this process holds (``app.state.fga``), or nothing when it asks OpenFGA nothing."""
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
