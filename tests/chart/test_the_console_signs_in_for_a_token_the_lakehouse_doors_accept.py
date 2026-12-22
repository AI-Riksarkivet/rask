"""The console's `/config.json` asks the lakehouse's issuer, as a public client its Dex declares, for a token the governed doors accept.

The browser signs in with PKCE and holds no secret, so the client must be public. Dex puts the lakehouse's audience in a
token only for the cross-client scope, and the `federated_claims` a connector map reads only for `federated:id`, so the
chart adds those scopes to whatever `console.oidc.scopes` names. The Vite dev server on :5173 is an origin of its own.
"""

import json
from typing import Final

import pytest
import yaml

from tests.chart.chart_render import containers, env_of, render, render_fixture


_ISSUER: Final = "https://idp.example.com/dex"


@pytest.mark.parametrize(
    ("naming", "federated", "person_env"),
    [
        pytest.param((), ["federated:id"], {"RASK_OIDC_IDP_ID": "dex", "RASK_OIDC_CONNECTORS": '{"local":"dex"}'}, id="a-dex-named-connector-by-connector"),
        pytest.param(
            ("--set-string", "auth.oidc.idpId=corp", "--set-json", 'auth.oidc.subjectClaims=["sub"]'),
            [],
            {"RASK_OIDC_IDP_ID": "corp", "RASK_OIDC_SUBJECT_CLAIMS": '["sub"]'},
            id="any-openid-provider-read-by-subject",
        ),
        pytest.param(
            (
                "--set-string",
                "auth.oidc.idpId=corp",
                "--set-json",
                'auth.oidc.subjectClaims=["sub"]',
                "--set-json",
                'auth.oidc.clientMarker={"claim":"idtyp","value":"app"}',
                "--set-json",
                'auth.oidc.providers=[{"issuer":"https://partner.example.com","idpId":"partner","clientMarker":{"claim":"client_id"}}]',
            ),
            [],
            {
                "RASK_OIDC_IDP_ID": "corp",
                "RASK_OIDC_SUBJECT_CLAIMS": '["sub"]',
                "RASK_OIDC_CLIENT_MARKER": '{"claim":"idtyp","value":"app"}',
                "RASK_OIDC_PROVIDERS": '[{"client_marker":{"claim":"client_id"},"idp_id":"partner","issuer":"https://partner.example.com"}]',
            },
            id="further-issuers-and-a-client-marker",
        ),
    ],
)
def test_the_console_config_names_the_issuer_a_public_client_and_the_scopes_the_lakehouse_doors_require(
    naming: tuple[str, ...], federated: list[str], person_env: dict[str, str]
) -> None:
    lakehouse = render(
        "--set", "image.localImages=true", "--set-string", f"auth.oidc.issuer={_ISSUER}", "--set-json", 'console.oidc.scopes=["openid"]', *naming
    )
    dex = render_fixture("dex")

    [config] = [
        json.loads(doc["data"]["config.json"]) for doc in lakehouse if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "rask-console-config"
    ]
    [catalog_env] = [env_of(container) for workload, name, container in containers(lakehouse) if workload == "Deployment/rask-catalog" and name == "catalog"]
    audience = catalog_env["RASK_OIDC_AUDIENCE"]
    naming_env = {
        key: value
        for key, value in catalog_env.items()
        if key.startswith("RASK_OIDC_")
        and key not in {"RASK_OIDC_ENABLED", "RASK_OIDC_ISSUER", "RASK_OIDC_AUDIENCE", "RASK_OIDC_ALLOW_INSECURE", "RASK_OIDC_DISCOVERY_URL"}
    }
    [dex_config] = [yaml.safe_load(doc["data"]["config.yaml"]) for doc in dex if doc.get("kind") == "ConfigMap"]
    declared = {client["id"]: client for client in dex_config["staticClients"]}

    assert (config["issuer"], config["clientId"]) == (_ISSUER, "rask-console")
    assert (config["scopes"], naming_env) == (["openid", *federated, f"audience:server:client_id:{audience}"], person_env)
    assert (declared[config["clientId"]].get("public"), "secret" in declared[config["clientId"]]) == (True, False)
    assert dex_config["web"].get("allowedOrigins") == ["http://localhost:5173"]
    # With login sessions on, Dex's end-session endpoint refuses a redirect the client did not register, and the console
    # signs out to the root of whichever origin serves it.
    [dex_env] = [env_of(container) for workload, name, container in containers(dex) if name == "dex"]
    assert (dex_env.get("DEX_SESSIONS_ENABLED"), dex_config["sessions"]) == ("true", {"absoluteLifetime": "24h", "validIfNotUsedFor": "1h"})
    assert declared[config["clientId"]]["postLogoutRedirectURIs"] == ["http://localhost:8080/", "http://localhost:5173/"]
    # Unbounded, an open tab would renew its session with refresh tokens for ever.
    assert ("refresh_token" in dex_config["oauth2"]["grantTypes"], dex_config["expiry"]) == (
        True,
        {"idTokens": "2h", "refreshTokens": {"validIfNotUsedFor": "1h", "absoluteLifetime": "24h"}},
    )
