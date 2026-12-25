"""Every event signer has its key, and every pod that verifies signed events holds the same set of signers.

Nothing here seeds the platform's secret store, so a render against one is refused until the operator attests its signing
keys, bus users and store events. A door verifying against another set would refuse honest events, or act on one the
others refuse.
"""

import json
import subprocess
from typing import Final

import pytest

from lakehouse.governed.signing_key import signing_key_secret, signing_public_secret
from tests.chart import chart_render
from tests.chart.chart_render import DEFAULT_ARGS


#: Naming the platform's secret store makes this a real deployment; the rest is what one needs, so that only the refusal
#: under test can fire.
_PLATFORM_STORE = (
    "--set",
    "route.hostnames[0]=lance.example.com",
    "--set",
    "openbao.enabled=false",
    "--set-string",
    f"openbao.externalAddr={chart_render.SECRET_STORE_URL}",
    "--set",
    "dex.enabled=false",
    "--set",
    "auth.oidc.idpId=corp",
    "--set",
    "auth.oidc.connectors.ldap=corp",
    "--set-string",
    "auth.bootstrapAdmin=corp~estate-admin",
    "--set",
    "objectStore.enabled=false",
    "--set-string",
    "objectStore.externalEndpoint=https://s3.example.com",
    "--set",
    "postgres.enabled=false",
    "--set-string",
    "postgres.externalHost=pg.example.com",
    "--set-string",
    r"openfga.podAnnotations.rask\.dev/openfga-datastore=pg.example.com:5432/openfga",
)


def _signers(docs: tuple[dict, ...]) -> list[str]:
    """The identities the Deployments sign as, from the env the chart renders on them."""
    return sorted(
        {
            env["RASK_SIGNING_IDENTITY"]
            for _, _, container in chart_render.containers(docs)
            if "RASK_SIGNING_IDENTITY" in (env := chart_render.env_of(container))
        }
    )


#: The apps that verify signed events, and whether they take control events.
_DOOR_APPS = {"maintenance.worker": False, "catalog.main:app": True}
#: The env switch that turns an app's verifying lane on, where it has one.
_DOOR_SWITCH = {"maintenance.worker": "MAINTENANCE_ARRIVAL_ENABLED"}
_DOOR_ENV = ("RASK_SIGNATURE_DOORS", "RASK_EVENT_SIGNERS", "RASK_EVENT_DELEGATORS", "RASK_CONTROL_SIGNER_ROLES")
_CONTROL_HOSTS = frozenset({"Deployment/rask-catalog", "Deployment/rask-catalog-rows"})
_ALL_HOSTS = _CONTROL_HOSTS | {"Deployment/rask-maintenance-worker"}


def _app(container: dict) -> str:
    """What the container runs: the `module:attribute` its uvicorn serves, or the module `python -m` starts."""
    if target := chart_render.uvicorn_target(container):
        return target
    args = [str(part) for part in container.get("args") or []]
    return args[args.index("-m") + 1] if "-m" in args[:-1] else ""


def _door_hosts(docs: tuple[dict, ...]) -> dict[str, str]:
    """`kind/name` -> the app it runs, for every workload whose app hosts a door."""
    return {
        workload: _app(container)
        for workload, _, container in chart_render.containers(docs)
        if _app(container) in _DOOR_APPS
        and (_app(container) not in _DOOR_SWITCH or chart_render.env_of(container).get(_DOOR_SWITCH[_app(container)]) == "true")
    }


def _door_env(docs: tuple[dict, ...]) -> dict[str, dict[str, object]]:
    """`kind/name` -> the doors' settings it carries, the JSON ones parsed, for every workload that carries any."""
    carried: dict[str, dict[str, object]] = {}
    for workload, _, container in chart_render.containers(docs):
        env = chart_render.env_of(container)
        if door := {name: env[name] if name == "RASK_SIGNATURE_DOORS" else json.loads(env[name]) for name in _DOOR_ENV if name in env}:
            carried[workload] = door
    return carried


def _identities_running(docs: tuple[dict, ...], app: str) -> list[str]:
    """The identities the pods running `app` sign as."""
    return sorted(
        {
            env["RASK_SIGNING_IDENTITY"]
            for _, _, container in chart_render.containers(docs)
            if _app(container) == app and "RASK_SIGNING_IDENTITY" in (env := chart_render.env_of(container))
        }
    )


#: What a deployer attests of the platform's services, one refusal each: the signing keys, the bus users, and the object
#: store's change events.
_ATTESTED: Final = frozendict({"signing": "signing.provisioned=true", "nats": "nats.auth.provisioned=true", "events": "objectStore.events.provisioned=true"})


def _refusal_without(attestation: str) -> str:
    """The render's refusal when every attestation but `attestation` is given, so only its own guard can fire."""
    others = [arg for name, value in _ATTESTED.items() if name != attestation for arg in ("--set", value)]
    with pytest.raises(subprocess.CalledProcessError) as refused:
        chart_render.render(*DEFAULT_ARGS, *_PLATFORM_STORE, *others)
    return refused.value.stderr


def test_a_store_nothing_seeds_is_refused_until_the_operator_attests_its_signing_keys_bus_users_and_store_events() -> None:
    default = chart_render.render(*DEFAULT_ARGS)
    identities, users = _signers(default), chart_render.nats_users(default)
    assert identities and users, "the default render has no signer or no bus user, so the refusals below would name nothing"

    message = _refusal_without("signing")
    missing = [name for identity in identities for name in (signing_public_secret(identity), signing_key_secret(identity)) if name not in message]
    assert not missing, f"the refusal does not name {missing}, so the operator cannot tell which secrets to create"

    # The bus's own configuration is its operator's, so the refusal must not ask for it.
    message = _refusal_without("nats")
    names = {f"nats-user-{user}" for user in users}
    assert not [name for name in names if name not in message], f"the refusal does not name {sorted(n for n in names if n not in message)}"
    assert "nats-route" not in message and "nats-server" not in message, "the refusal asks the operator to attest the bus's own config"

    message = _refusal_without("events")
    assert ("store.events" in message, "s3:ObjectCreated:*" in message, "objectStore.events.provisioned" in message) == (True, True, True), message

    docs = chart_render.render(*DEFAULT_ARGS, *_PLATFORM_STORE, *(arg for value in _ATTESTED.values() for arg in ("--set", value)))
    assert _signers(docs) == identities, "an attested store must still render every signer's identity"
    assert not [name for _, name, _ in chart_render.containers(docs) if name == "mint"], "only the dev store has a mint step to run"
    assert not chart_render.nats_users(docs), "the dev seed issues users for a bus or a store it does not provision"


@pytest.mark.parametrize(
    ("overlay", "doors", "door_hosts"),
    [
        pytest.param((), "enforce", _ALL_HOSTS, id="the-doors-enforcing-by-default-with-the-store-and-auth"),
        pytest.param(("--set", "catalog.controlEmit=false"), "enforce", _ALL_HOSTS, id="the-commit-feed-verifies-with-control-events-off"),
        # Maintenance then holds an empty role, which is no error: nothing it would sign can arrive.
        pytest.param(
            ("--set", "signing.doors=enforce", "--set", "maintenance.enabled=false"), "enforce", _CONTROL_HOSTS, id="the-mode-asked-with-maintenance-off"
        ),
        pytest.param(("--set-string", "signing.doors=off"), "off", _ALL_HOSTS, id="the-doors-off"),
        pytest.param(("--set", "auth.enabled=false"), None, _ALL_HOSTS, id="no-door-mode-without-auth"),
    ],
)
def test_every_verifier_is_told_exactly_the_rendered_signers_and_the_catalog_reads_their_keys_in_every_mode(
    overlay: tuple[str, ...],
    doors: str | None,
    door_hosts: frozenset[str],
) -> None:
    docs = chart_render.render(*DEFAULT_ARGS, *overlay)

    hosts = _door_hosts(docs)
    assert hosts.keys() == door_hosts, f"the pods whose app hosts a door are not the ones this case names: {sorted(hosts)}"
    # Each service that emits control events, with the identities its pods sign as.
    roles = {
        "catalog": _identities_running(docs, "catalog.main:app"),
        "maintenance": _identities_running(docs, "maintenance.worker"),
    }
    assert roles["catalog"], f"a role no rendered pod signs as makes the role map's comparison vacuous: {roles}"
    # Only the catalog, which authenticated the person, may sign on a person's behalf.
    door: dict[str, object] = (
        {} if doors is None else {"RASK_SIGNATURE_DOORS": doors, "RASK_EVENT_SIGNERS": _signers(docs), "RASK_EVENT_DELEGATORS": roles["catalog"]}
    )
    # The catalog's relay verifies each event it publishes, whatever the doors do.
    relay: dict[str, object] = {"RASK_CONTROL_SIGNER_ROLES": roles}
    expected = {workload: settings for workload, app in hosts.items() if (settings := door | (relay if _DOOR_APPS[app] else {}))}
    assert _door_env(docs) == expected, "the verifier settings are not the sets the doors admit, in the asked mode, on exactly the pods that verify"

    readable = json.loads(chart_render.store_identities(docs)["policy-rask-catalog.json"])["path"]
    unreadable = [identity for identity in _signers(docs) if f"secret/data/{signing_public_secret(identity)}" not in readable]
    assert not unreadable, f"the catalog may not read the public keys of {unreadable}, so its relay stops at the first event they sign"
