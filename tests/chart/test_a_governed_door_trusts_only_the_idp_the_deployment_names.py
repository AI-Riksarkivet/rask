"""Every governed door trusts the identity provider the deployment names, reached over https unless it is the development Dex.

Without the development Dex nothing in the render may name it: a workload that took the name `rask-dex` would otherwise be
sent credentials.
"""

import json
import subprocess

import pytest

from tests.chart.chart_render import (
    DEFAULT_ARGS,
    PROD_ARGS,
    PUBLIC_SA_ISSUER_ARGS,
    PUBLIC_SA_ISSUER_URL,
    containers,
    env_of,
    pod_template,
    render,
    render_text,
)


_PLATFORM_IDP = "https://idp.platform.example/realms/rask"
_DEV_ISSUER = "http://localhost:8080/dex"

#: The overlay, the issuer it names, and what every governed door then carries: (issuer, allow-insecure, discovery URL).
_OVERLAYS = {
    "prod": ((*PROD_ARGS, "--set-string", f"auth.oidc.issuer={_PLATFORM_IDP}"), (_PLATFORM_IDP, "false", None)),
    "dev-dex": ((*DEFAULT_ARGS, "--set-string", f"auth.oidc.issuer={_DEV_ISSUER}"), (_DEV_ISSUER, "true", "http://rask-dex:5556/dex")),
}


@pytest.mark.parametrize("overlay", sorted(_OVERLAYS))
def test_every_door_trusts_the_named_issuer_and_only_the_dev_dex_is_reached_over_http(overlay: str) -> None:
    args, door = _OVERLAYS[overlay]
    docs = render(*args)
    found = [(f"{workload}/{name}", env_of(container)) for workload, name, container in containers(docs)]

    doors = {
        where: (env["RASK_OIDC_ISSUER"], env.get("RASK_OIDC_ALLOW_INSECURE"), env.get("RASK_OIDC_DISCOVERY_URL"))
        for where, env in found
        if env.get("RASK_OIDC_ENABLED") == "true"
    }
    assert {"Deployment/rask-catalog/catalog"} <= doors.keys(), f"{overlay}: no governed door rendered: {sorted(doors)}"
    assert set(doors.values()) == {door}, f"{overlay}: a door trusts something other than the named issuer: {doors}"

    if door[2] is None:
        dev_dex = sorted(f"{doc['kind']}/{doc['metadata']['name']}" for doc in docs if "rask-dex" in json.dumps(doc))
        assert not dev_dex, f"{overlay}: without the development Dex the render still sends something to it: {dev_dex}"


#: The bundled OpenFGA fetches the issuer's keys itself where no mirror serves them.
_PUBLIC = (*PUBLIC_SA_ISSUER_ARGS, "--set-string", f"openfga.authn.oidc.issuer={PUBLIC_SA_ISSUER_URL}")


@pytest.mark.parametrize(
    ("values", "door", "readers"),
    [
        pytest.param(
            (),
            ("/var/run/secrets/rask/sa-fetch/token", "/var/run/secrets/rask/sa-fetch/ca.crt"),
            ["Deployment/rask-catalog", "Deployment/rask-catalog-rows", "Deployment/rask-issuer-mirror"],
            id="private",
        ),
        pytest.param(_PUBLIC, (None, None), [], id="public"),
    ],
)
def test_a_door_reads_the_service_account_issuer_as_the_cluster_serves_it(
    values: tuple[str, ...], door: tuple[str | None, str | None], readers: list[str]
) -> None:
    """An issuer that answers only the cluster's own CA and a token is read with both, and mirrored for the verifiers that
    hold neither. A public one chains to a public CA, so a door given the cluster's would refuse its certificate and with
    it every service."""
    docs = render(*DEFAULT_ARGS, *values)
    catalog = next(env_of(c) for workload, name, c in containers(docs) if (workload, name) == ("Deployment/rask-catalog", "catalog"))
    holding = [
        f"{doc['kind']}/{doc['metadata']['name']}"
        for doc in docs
        for volume in (pod_template(doc) or {"spec": {}})["spec"].get("volumes") or []
        if volume["name"] == "sa-fetch"
    ]

    assert (catalog.get("RASK_SA_FETCH_TOKEN_FILE"), catalog.get("RASK_SA_CA_FILE")) == door
    assert sorted(holding) == readers


_PARTNER = "https://partner.example.com"


@pytest.mark.parametrize(
    ("values", "refusal"),
    [
        pytest.param(
            ("--set", "dex.enabled=false", "--set-string", "auth.oidc.issuer=http://idp.platform.example"),
            "auth.oidc.issuer=http://idp.platform.example is not https",
            id="an-issuer-over-http-without-the-development-dex",
        ),
        pytest.param(
            ("--set-json", f'auth.oidc.providers=[{{"issuer":"{_PARTNER}","idpId":"dex"}}]'), "names the idp id dex, which", id="two-issuers-name-one-idp-id"
        ),
        pytest.param(("--set-json", f'auth.oidc.providers=[{{"issuer":"{_DEV_ISSUER}","idpId":"partner"}}]'), "is not https", id="a-further-issuer-over-http"),
        pytest.param(
            ("--set-json", f'auth.oidc.providers=[{{"issuer":"{_PARTNER}","idpId":"partner"}},{{"issuer":"{_PARTNER}/","idpId":"other"}}]'),
            "named as an issuer twice",
            id="one-further-issuer-named-twice",
        ),
        pytest.param(
            ("--set-json", f'auth.oidc.providers=[{{"issuer":"{_PARTNER}","idpId":"partner","clientMarker":{{"claim":"sub"}}}}]'),
            "never one every token carries",
            id="a-client-marker-every-token-carries",
        ),
    ],
)
def test_an_issuer_the_doors_could_not_name_callers_by_is_refused_at_render(values: tuple[str, ...], refusal: str) -> None:
    """Rendered, each of these would crash-loop the doors at boot."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_text(*DEFAULT_ARGS, "--set-string", f"auth.oidc.issuer={_DEV_ISSUER}", *values)

    assert refusal in refused.value.stderr
