"""The principal a bearer proves, which a suite asks the catalog for.

No token carries it whole: Dex reports the connector and the user id, and the deployment maps the connector to the
identity provider's id that begins the principal (`auth.oidc.connectors`).
"""

import os

import requests


#: The client a suite signs in as: the development Dex's sign-in client, the dex fixture's `clientId`.
DEX_CLIENT = os.environ.get("LANCE_E2E_OIDC_CLIENT_ID", "rask-web")

#: The lakehouse's audience, which every governed door requires in a token.
DEX_AUDIENCE = os.environ.get("LANCE_E2E_OIDC_AUDIENCE", "rask-lakehouse")

#: The scope a suite's password grant asks Dex for. `federated:id` makes Dex report the connector and the user id, and
#: the last one puts the lakehouse's audience in the token, which Dex does only for a client the audience client trusts.
DEX_SCOPE = f"openid email federated:id audience:server:client_id:{DEX_AUDIENCE}"


def principal_of(catalog: str, bearer: str) -> str:
    """The principal key the catalog derives for `bearer`."""
    answer = requests.get(f"{catalog.rstrip('/')}/management/v1/me", headers={"authorization": f"Bearer {bearer}"}, timeout=30)
    assert answer.status_code == 200, f"GET /management/v1/me -> {answer.status_code}: {answer.text[:300]}"
    return str(answer.json()["sub"])
