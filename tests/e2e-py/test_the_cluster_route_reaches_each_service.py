"""Each public `/api/*` prefix reaches its service through the cluster's Gateway, and the service refuses an anonymous caller.

No rask process sits between the edge and a service (ADR 0156, ADR 0165): the Gateway's HTTPRoutes map each prefix onto a
Service, rewriting the prefix where the service serves another path, and each service authenticates every request
itself. One anonymous request per prefix proves both halves at once: an RFC 9457 `unauthenticatederror` comes only from
a rask service's own door (the Gateway answers an unrouted path with its own 404), so the route reached the service, the
rewrite landed on a route it serves, and the door refused. The routes publish each service's doors by name, so what a pod
answers only for its platform (its probes) falls to the console's `/` and its 404.

A lakehouse prefix whose door verifies a person also refuses a token the IdP issued for another client: the same person's
token from the sign-in client without the lakehouse's audience ([[LH-515]]).

Run against a deployed estate, or `make e2e-edge`:

    RASK_E2E_EDGE_URL=http://<gateway-address> LANCE_E2E_DEX=http://<dex>/dex uv run pytest tests/e2e-py/test_the_cluster_route_reaches_each_service.py -v
"""

import http.client
import os
import time
from urllib.parse import urlsplit

import pytest
import requests
from credentials import Credential, credential
from principals import DEX_CLIENT


EDGE = os.environ.get("RASK_E2E_EDGE_URL", "").rstrip("/")
DEX = os.environ.get("LANCE_E2E_DEX", "").rstrip("/")
CATALOG = os.environ.get("LANCE_E2E_CATALOG_URL", "").rstrip("/")
#: How long the estate's Gateway keeps an idle backend connection pooled: Traefik's default serversTransport
#: `idleConnTimeout`, 90 s, on the k3s estate. An estate behind another Gateway names its own.
GATEWAY_IDLE_SECONDS = float(os.environ.get("RASK_E2E_GATEWAY_IDLE_SECONDS", "91"))
DEX_SECRET = credential(Credential.DEX_SECRET, "lance-catalog-secret")

pytestmark = [pytest.mark.e2e, pytest.mark.edge]

#: One route per public prefix the lakehouse publishes, each a door that verifies a person's token, with the method that
#: reaches it.
_PROBES = [
    ("GET", "/api/catalog/management/v1/me"),
    ("GET", "/api/catalog/management/v1/commit-events?limit=1"),
]


#: What a service's pod answers for its own platform (the kubelet's probes), which
#: the route publishes under no prefix: the console's server answers each 404.
_UNPUBLISHED = [
    ("GET", "/api/catalog/readyz"),
]


@pytest.fixture(scope="module")
def another_audience() -> str:
    """alice's access token from the sign-in client, asked for without the lakehouse's audience: `aud` names that client."""
    if not DEX:
        pytest.skip("set LANCE_E2E_DEX (see module docstring)")
    form = {"grant_type": "password", "client_id": DEX_CLIENT, "username": "alice@example.com", "password": "password", "scope": "openid email federated:id"}
    if DEX_SECRET:
        form["client_secret"] = DEX_SECRET
    answer = requests.post(f"{DEX}/token", data=form, timeout=15)
    answer.raise_for_status()
    return str(answer.json()["access_token"])


@pytest.fixture(scope="module")
def edge() -> str:
    if not EDGE:
        pytest.skip("set RASK_E2E_EDGE_URL (see module docstring)")
    return EDGE


@pytest.mark.parametrize(("method", "path"), _PROBES)
def test_an_anonymous_request_reaches_the_service_and_is_refused_there(edge: str, method: str, path: str) -> None:
    response = requests.request(method, f"{edge}{path}", json={} if method == "POST" else None, timeout=15)

    assert response.status_code == 401, (response.status_code, response.text[:300])
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["type"] == "https://lance.org/problems/unauthenticatederror"


@pytest.mark.parametrize(("method", "path"), _UNPUBLISHED)
def test_a_route_only_the_pod_answers_is_not_published_at_the_edge(edge: str, method: str, path: str) -> None:
    response = requests.request(method, f"{edge}{path}", timeout=15)

    assert (response.status_code, response.json()) == (404, {"detail": f"no route serves {path}"})


def test_the_catalog_keeps_an_idle_connection_open_while_the_gateway_pools_it() -> None:
    """A Gateway reuses an idle backend connection for as long as it pools one (Traefik 90 s, Envoy 1 h). A catalog that
    closes it first races the Gateway's next request on it, and the Gateway answers that request 502 itself: measured
    2026-12-19 (XC-244) on uvicorn's 5 s default, 3 in 40 POSTs sent through the edge 5.0 s apart, none at 4.5 s or 5.5 s."""
    if not CATALOG:
        pytest.skip("set LANCE_E2E_CATALOG_URL (see module docstring)")
    address = urlsplit(CATALOG)
    connection = http.client.HTTPConnection(address.hostname or "", address.port or 80, timeout=15)
    connection.request("GET", "/livez")
    connection.getresponse().read()
    # The idle time is the claim, so it is waited out rather than polled.
    time.sleep(GATEWAY_IDLE_SECONDS)

    connection.request("GET", "/livez")
    answer = connection.getresponse()

    assert answer.status == 200
    connection.close()


@pytest.mark.parametrize(("method", "path"), _PROBES)
def test_a_token_issued_for_another_audience_is_refused_at_each_lakehouse_door(edge: str, another_audience: str, method: str, path: str) -> None:
    response = requests.request(method, f"{edge}{path}", headers={"authorization": f"Bearer {another_audience}"}, timeout=15)

    assert response.status_code == 401, (response.status_code, response.text[:300])
    assert response.json()["type"] == "https://lance.org/problems/unauthenticatederror"
