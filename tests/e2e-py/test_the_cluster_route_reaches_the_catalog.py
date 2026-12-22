"""The catalog's public paths reach it through the cluster's Gateway, and the catalog itself refuses an unproven caller.

An `unauthenticatederror` problem comes only from the catalog, so one refused request shows that the route reached it.
Set `RASK_E2E_EDGE_URL` to the Gateway, `LANCE_E2E_DEX` to the Dex issuer and `LANCE_E2E_CATALOG_URL` to the catalog.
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
#: One second past the time the Gateway keeps an idle connection to the catalog: 90 s in Traefik (`idleConnTimeout`).
GATEWAY_IDLE_SECONDS = float(os.environ.get("RASK_E2E_GATEWAY_IDLE_SECONDS", "91"))
DEX_SECRET = credential(Credential.DEX_SECRET, "lance-catalog-secret")

pytestmark = [pytest.mark.e2e, pytest.mark.edge]

#: Doors on both paths the catalog's route publishes: its management API and the Lance Namespace spec's.
_PROBES = [
    ("GET", "/api/catalog/management/v1/me"),
    ("GET", "/api/catalog/management/v1/commit-events?limit=1"),
    ("POST", "/api/catalog/v1/namespace/$/describe"),
]


#: What the pod answers only for the kubelet. At the edge such a path falls to the console, whose server answers the 404.
_UNPUBLISHED = [
    ("GET", "/api/catalog/readyz"),
]


@pytest.fixture(scope="module")
def another_audience() -> str:
    """alice's access token, asked for without the lakehouse's audience, so its `aud` names the sign-in client."""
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
    """A catalog that closed the connection first would race the Gateway's next request on it, which the Gateway then answers
    with a 502. uvicorn closes an idle connection after 5 s by default."""
    if not CATALOG:
        pytest.skip("set LANCE_E2E_CATALOG_URL (see module docstring)")
    address = urlsplit(CATALOG)
    connection = http.client.HTTPConnection(address.hostname or "", address.port or 80, timeout=15)
    connection.request("GET", "/livez")
    connection.getresponse().read()
    # The idle time is what the test is about, so it cannot be polled.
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
