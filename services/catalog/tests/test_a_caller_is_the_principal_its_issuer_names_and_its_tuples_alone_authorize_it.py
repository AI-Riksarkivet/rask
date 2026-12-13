"""At the catalog every caller is the principal its issuer names, `<idp-id>~<claim>`, and OpenFGA alone authorizes it.

[[LH-474]], ADR 0156 C5. A pipeline on Kubernetes authenticates with its own namespace's service-account token: the
door verifies it offline against the cluster issuer (signature, `iss`, the door's audience, expiry) and the caller is
`kubernetes~system:serviceaccount:<ns>:<sa>`, from any namespace, with no list of accounts in front of the door. A token
another key signed under the issuer's name, or one minted for another door, authenticates nobody.

[[XC-214]], ADR 0208. At any OpenID provider a person is `<idp-id>~<subject>`: the idp id the deployment names for the
issuer (`RASK_OIDC_IDP_ID`, or a further issuer's in `RASK_OIDC_PROVIDERS`) and the first of its subject claims the token
carries, `sub` by default (`conftest.OidcIssuer`). A token from an issuer the deployment does not name is refused 401 before any naming rule runs,
which `a-token-another-clusters-issuer-signed` pins.

[[LH-063]], ADR 0159 D5. Behind a Dex mapped connector by connector a person is `<idp-id>~<user id>`: the idp id the
deployment names for the Dex connector that authenticated them (`RASK_OIDC_CONNECTORS`), and the upstream user id Dex
reports in `federated_claims`, never Dex's own `sub`, which encodes the connector (measured on the dev Dex v2.42.0,
`conftest.dex_subject`). So a connector renamed under the same idp id keeps every grant, and a token that names no
mapped connector names nobody.

ADR 0181, ADR 0208. A client signed in for itself with the client-credentials grant is the machine
`<issuer's idp id>-client~<client id>` (`dex-client~` at a Dex named `dex`): its token carries the mark its issuer is
configured with, or else its `sub` is the client's, equal to the `client_id` it names (RFC 9068 § 2.2, `conftest.OidcIssuer.mint_client`), or, at
Dex, Dex's encoding of the client named in `azp` under the empty connector id no connector may carry
(`conftest.DexIssuer.mint_client`). A person's token that asked for another audience carries
`azp` too, but its `sub` encodes a connector, so without federated claims it still names nobody.

What a subject may do is decided by the tuples that name it, as the `user` OpenFGA accepts: `user:` and the principal,
percent-encoded. A user id may carry one `:` only (measured on the live store 2026-10-14:
`user:kubernetes~system:serviceaccount:default:rask-sa-maintenance` is refused "the 'user' field is malformed", HTTP 400)
and a `#` makes it a userset, so neither reaches the store unencoded.

The catalog app as deployed, on a real `dir` namespace, with authentication on: its lifespan builds the verifiers from
these settings, and the deployed OpenFGA client against a store of the test's own on the pinned server, which holds one
tuple per principal granted below and refuses a user id that is not one user as the live store does. A caller admitted is
therefore the one user its tuple names, and a caller refused holds none.
"""

import json
import time
import uuid
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx2
import jwt
import pyarrow as pa
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from lance_namespace import connect
from lance_namespace_urllib3_client.models import CreateNamespaceRequest

from catalog.api.dependencies import get_control_emitter
from catalog.services import warehouses
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from tests.app_state import app_of
from tests.control_emitter_double import ControlEmitterDouble


#: A pipeline's own account in a namespace the release knows nothing about.
_PIPELINE_NS, _PIPELINE_SA = "etl-team", "nightly-pipeline"
#: The OpenFGA user that account is, which one tuple below names.
_PIPELINE_USER = f"user:kubernetes~system%3Aserviceaccount%3A{_PIPELINE_NS}%3A{_PIPELINE_SA}"

#: A person's upstream user id, reported by the Dex connector `corp`, which was renamed `corp-v2`: the deployment maps
#: both ids to the idp id `corp`, as an operator does across the rename.
_PERSON_ID = "4f1c2b9e-7d3a-4e8f-9a6b-0c5d2e1f3a7b"
_CONNECTORS = {"corp": "corp", "corp-v2": "corp"}
_PERSON_USER = f"user:corp~{_PERSON_ID}"
#: An upstream user id carrying `#`, and the one user it is.
_HASHED_ID = "corp#7"
_HASHED_USER = "user:corp~corp%237"
#: An upstream user id carrying `|`, as Auth0 names its people, and the one user it is.
_PIPED_ID = "auth0|5f7c8ec7c33c6c004bbafe82"
_PIPED_USER = "user:corp~auth0%7C5f7c8ec7c33c6c004bbafe82"
#: A pipeline outside Kubernetes, signed in as its own Dex client, and the one user that client is.
_CLIENT_ID = "nightly-etl"
_CLIENT_USER = f"user:dex-client~{_CLIENT_ID}"
#: A person at an OpenID provider that is not Dex: the subject it issues them, and the one user they are there.
_OIDC_SUBJECT = "248289761001"
_OIDC_PERSON_USER = f"user:corp~{_OIDC_SUBJECT}"
#: The same client id signed in for itself at that provider, and at a second one, `partner`, which marks its app-only
#: tokens `idtyp: app` and gives them a `sub` that is not the client's, as Entra does: two machines, one per issuer.
_OIDC_CLIENT_USER = f"user:corp-client~{_CLIENT_ID}"
_PARTNER_CLIENT_USER = f"user:partner-client~{_CLIENT_ID}"
#: And at a third, `ops`, whose client tokens carry `client_id` with a `sub` that is the client's hidden service-account
#: user, as Keycloak's do.
_OPS_CLIENT_USER = f"user:ops-client~{_CLIENT_ID}"
#: A person at the second provider, and the one user they are there.
_PARTNER_SUBJECT = "f3a1c9e2-6b7d-4e2a-9c1f-8d3e2b4a5c6d"
_PARTNER_PERSON_USER = f"user:partner~{_PARTNER_SUBJECT}"
#: Every user a tuple below grants the namespace's read to.
_GRANTED = (
    _PIPELINE_USER,
    _PERSON_USER,
    _HASHED_USER,
    _PIPED_USER,
    _CLIENT_USER,
    _OIDC_PERSON_USER,
    _OIDC_CLIENT_USER,
    _PARTNER_CLIENT_USER,
    _PARTNER_PERSON_USER,
    _OPS_CLIENT_USER,
)


@contextmanager
def _catalog(person_issuer: dict[str, str], sa_issuer: Any, store: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Generator[tuple[TestClient, Any]]:
    env = {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path),
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "RASK_OIDC_ENABLED": "true",
        "RASK_OIDC_AUDIENCE": "lance-catalog",
        "RASK_OIDC_ALLOW_INSECURE": "true",
        **person_issuer,
        "RASK_SA_ISSUER": sa_issuer.issuer,
        "RASK_SA_AUDIENCE": "rask-catalog",
        "RASK_SA_FETCH_TOKEN_FILE": str(sa_issuer.fetch_token_file),
        "RASK_SA_CA_FILE": str(sa_issuer.ca_file),
        "RASK_FGA_ENABLED": "true",
        "RASK_FGA_API_URL": store.url,
        "RASK_FGA_STORE_ID": store.store_id,
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # The namespace the request reads, holding the uuid the catalog mints for one: the object its grants are held by.
    db = f"namespace:{uuid.uuid4()}"
    estate = connect("dir", {"root": str(tmp_path)})
    warehouses.ensure_catalog_row(estate, "lance_catalog")
    estate.create_namespace(CreateNamespaceRequest(id=["lance_catalog", "db"], properties={UUID_PROPERTY: db.removeprefix("namespace:")}))

    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    # The namespace the request reads, a reader's on it for the pipeline's account, the person, the user ids carrying `#`
    # and `|` and each client and person below; and the root object the access-admin door's gate checks, owned by the
    # person.
    store.write(
        *((user, "reader", db) for user in _GRANTED),
        (_PERSON_USER, "owner", "estate:rask"),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, store
    app.dependency_overrides.clear()
    get_settings.cache_clear()


@pytest.fixture
def catalog(sa_issuer: Any, dex_issuer: Any, openfga_store: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, Any]]:
    """The catalog whose people sign in through a Dex that brokers upstream providers, mapped connector by connector."""
    with _catalog(
        {"RASK_OIDC_ISSUER": dex_issuer.issuer, "RASK_OIDC_IDP_ID": "dex", "RASK_OIDC_CONNECTORS": json.dumps(_CONNECTORS)},
        sa_issuer,
        openfga_store,
        tmp_path,
        monkeypatch,
    ) as served:
        yield served


@pytest.fixture
def partner_issuer(oidc_issuer: Any) -> Iterator[Any]:
    """A second OpenID provider on loopback, of the same kind as `oidc_issuer`."""
    issuer = type(oidc_issuer)()
    yield issuer
    issuer.close()


@pytest.fixture
def ops_issuer(oidc_issuer: Any) -> Iterator[Any]:
    """A third OpenID provider on loopback, of the same kind as `oidc_issuer`."""
    issuer = type(oidc_issuer)()
    yield issuer
    issuer.close()


@pytest.fixture
def oidc_catalog(
    sa_issuer: Any,
    oidc_issuer: Any,
    partner_issuer: Any,
    ops_issuer: Any,
    openfga_store: Any,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, Any]]:
    """The catalog whose people sign in at two OpenID providers that are not Dex: `corp`, naming each by `oid` where the
    token carries one and by `sub` otherwise; `partner`, whose client tokens carry `idtyp: app` as their mark; and `ops`,
    whose client tokens carry `client_id` as theirs, whatever its value."""
    person_issuer = {
        "RASK_OIDC_ISSUER": oidc_issuer.issuer,
        "RASK_OIDC_IDP_ID": "corp",
        "RASK_OIDC_SUBJECT_CLAIMS": json.dumps(["oid", "sub"]),
        "RASK_OIDC_PROVIDERS": json.dumps(
            [
                {"issuer": partner_issuer.issuer, "idp_id": "partner", "client_marker": {"claim": "idtyp", "value": "app"}},
                {"issuer": ops_issuer.issuer, "idp_id": "ops", "client_marker": {"claim": "client_id"}},
            ]
        ),
    }
    with _catalog(person_issuer, sa_issuer, openfga_store, tmp_path, monkeypatch) as served:
        yield served


def _signed_by_another_key(issuer: str, kid: str) -> str:
    """A token claiming the cluster's issuer and its key id, signed by a key that issuer never published."""
    now = int(time.time())
    claims = {
        "iss": issuer,
        "sub": f"system:serviceaccount:{_PIPELINE_NS}:{_PIPELINE_SA}",
        "aud": ["rask-catalog"],
        "iat": now,
        "nbf": now,
        "exp": now + 600,
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(claims, rsa.generate_private_key(public_exponent=65537, key_size=2048), algorithm="RS256", headers={"kid": kid})


def _another_clusters_token(issuer: Any, directory: Any) -> str:
    """The pipeline's account as another cluster's issuer signs it: an issuer of the same kind, just not this door's."""
    other = type(issuer)(directory)
    try:
        return other.mint(_PIPELINE_SA, audience="rask-catalog", namespace=_PIPELINE_NS)
    finally:
        other.close()


def _describe(client: TestClient, token: str) -> httpx2.Response:
    return client.post("/v1/namespace/lance_catalog$db/describe", json={}, headers={"Authorization": f"Bearer {token}"})


@pytest.mark.parametrize(
    ("caller", "status"),
    [
        pytest.param("granted-account", 200, id="an-arbitrary-namespaces-account-holding-a-tuple"),
        pytest.param("ungranted-account", 403, id="an-account-holding-none"),
        pytest.param("another-door", 401, id="a-token-minted-for-another-door"),
        pytest.param("another-key", 401, id="a-token-claiming-the-issuer-signed-by-another-key"),
        pytest.param("another-issuer", 401, id="a-token-another-clusters-issuer-signed"),
        pytest.param("an-hour", 200, id="the-granted-account-with-a-token-minted-for-the-longest-lifetime-admitted"),
        pytest.param("a-year", 401, id="the-granted-account-with-a-token-minted-for-a-year"),
    ],
)
def test_a_service_account_token_is_its_subject_and_its_tuples_alone_authorize_it(
    catalog: tuple[TestClient, Any], sa_issuer: Any, tmp_path: Any, caller: str, status: int
) -> None:
    client, _ = catalog
    token = {
        "granted-account": lambda: sa_issuer.mint(_PIPELINE_SA, audience="rask-catalog", namespace=_PIPELINE_NS),
        "ungranted-account": lambda: sa_issuer.mint("other-job", audience="rask-catalog", namespace=_PIPELINE_NS),
        "another-door": lambda: sa_issuer.mint(_PIPELINE_SA, audience="rask-lineage", namespace=_PIPELINE_NS),
        "another-key": lambda: _signed_by_another_key(sa_issuer.issuer, sa_issuer.kid),
        "another-issuer": lambda: _another_clusters_token(sa_issuer, tmp_path),
        "an-hour": lambda: sa_issuer.mint(_PIPELINE_SA, audience="rask-catalog", namespace=_PIPELINE_NS, ttl=3600),
        "a-year": lambda: sa_issuer.mint(_PIPELINE_SA, audience="rask-catalog", namespace=_PIPELINE_NS, ttl=365 * 24 * 3600),
    }[caller]()

    answered = _describe(client, token)

    assert answered.status_code == status, answered.text


@pytest.mark.parametrize(
    ("connector", "user_id", "federated", "status"),
    [
        pytest.param("corp-v2", _PERSON_ID, True, 200, id="the-same-person-once-their-connector-is-renamed"),
        pytest.param("corp", _HASHED_ID, True, 200, id="a-user-id-carrying-a-hash-is-one-user-not-a-userset"),
        pytest.param("stray", _PERSON_ID, True, 401, id="a-connector-the-deployment-does-not-map"),
        pytest.param("corp", _PERSON_ID, False, 401, id="a-token-carrying-no-federated-claims"),
    ],
)
def test_a_person_is_the_principal_their_connector_maps_so_a_renamed_connector_keeps_the_grants(
    catalog: tuple[TestClient, Any], dex_issuer: Any, connector: str, user_id: str, federated: bool, status: int
) -> None:
    client, _ = catalog
    token = dex_issuer.mint(user_id, connector=connector, audience="lance-catalog", federated=federated)

    answered = _describe(client, token)

    assert answered.status_code == status, answered.text


@pytest.mark.parametrize(
    ("caller", "status"),
    [
        pytest.param("ungranted-client", 403, id="a-client-holding-none"),
        pytest.param("person-for-another-audience", 401, id="a-persons-token-naming-its-client-but-no-federated-claims"),
    ],
)
def test_a_dex_client_signed_in_for_itself_is_its_client_principal_and_its_tuples_alone_authorize_it(
    catalog: tuple[TestClient, Any], dex_issuer: Any, caller: str, status: int
) -> None:
    client, _ = catalog
    token = {
        "ungranted-client": lambda: dex_issuer.mint_client("other-job", audience="lance-catalog"),
        "person-for-another-audience": lambda: dex_issuer.mint(_PERSON_ID, connector="corp", audience="lance-catalog", federated=False, azp=_CLIENT_ID),
    }[caller]()

    answered = _describe(client, token)

    assert answered.status_code == status, answered.text


@pytest.mark.parametrize(
    ("caller", "owner"),
    [
        pytest.param("person", _PERSON_USER, id="a-person-creating-a-table-owns-it"),
        pytest.param("client", None, id="a-client-creating-a-table-is-a-machine-and-is-not-granted-owner"),
    ],
)
def test_a_dex_client_is_a_machine_so_a_table_it_creates_is_owned_by_its_project_not_by_it(
    catalog: tuple[TestClient, Any], dex_issuer: Any, caller: str, owner: str | None
) -> None:
    """A machine never owns what it creates: the project's admin owns it through the namespace (LH-433)."""
    client, store = catalog
    token = {
        "person": lambda: dex_issuer.mint(_PERSON_ID, connector="corp", audience="lance-catalog"),
        "client": lambda: dex_issuer.mint_client(_CLIENT_ID, audience="lance-catalog"),
    }[caller]()
    # The creator writes in the namespace it reads, the object its describe names.
    db = f"namespace:{_describe(client, token).json()['properties'][UUID_PROPERTY]}"
    store.write(({"person": _PERSON_USER, "client": _CLIENT_USER}[caller], "writer", db))
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))

    created = client.post(
        "/v1/table/lance_catalog$db$t/create", content=rows, headers={"Authorization": f"Bearer {token}", "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )

    assert created.status_code == 200, created.text
    owners = [user for user, relation, obj in store.tuples() if relation == "owner" and obj.startswith("table:")]
    assert owners == ([owner] if owner else []), f"owner tuples written: {owners}"


def test_the_actor_a_door_announces_is_the_one_user_its_callers_grants_name(catalog: tuple[TestClient, Any], dex_issuer: Any) -> None:
    """A person is one string across events, records and grants ([[LH-608]]): the actor an event names is the OpenFGA
    user every tuple naming them holds, so a client joining an event to the grants finds the person. Driven by an
    upstream user id carrying `|`, which an OpenFGA user id holds encoded."""
    client, store = catalog
    announced = ControlEmitterDouble()
    app_of(client).dependency_overrides[get_control_emitter] = lambda: announced
    token = dex_issuer.mint(_PIPED_ID, connector="corp", audience="lance-catalog")
    # The creator writes in the namespace it reads, the object its describe names.
    db = f"namespace:{_describe(client, token).json()['properties'][UUID_PROPERTY]}"
    store.write((_PIPED_USER, "writer", db))
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))

    created = client.post(
        "/v1/table/lance_catalog$db$t/create", content=rows, headers={"Authorization": f"Bearer {token}", "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )

    assert created.status_code == 200, created.text
    owners = {user for user, relation, obj in store.tuples() if relation == "owner" and obj.startswith("table:")}
    actors = {event.actor for event in announced.events if event.action == "table_created"}
    assert (actors, owners) == ({_PIPED_USER}, {_PIPED_USER})


#: The object a raw tuple names: a table's uuid's (ADR 0173 §8).
_TABLE = "table:0b6f8a52-4c1e-4f7a-9d3e-2a1c5b7e9f01"

#: The door's refusal of `alice`, bare or as the stored user id `user:alice`, which names the same string.
_NOT_A_PRINCIPAL = "'alice' is not a principal: 'alice' names no identity provider: a principal is '<idp-id>~<subject>'"
#: The door's refusal of a principal under an idp id no issuer of this catalog names, which names that idp id and none
#: the catalog's configuration names.
_NO_ISSUER_NAMES = "no issuer this deployment names gives the idp id 'okta', so 'okta~alice' is nobody a grant can reach"


@pytest.mark.parametrize(
    ("user", "status", "media", "answer", "written"),
    [
        pytest.param(
            "dex~alice",
            200,
            "application/json",
            {"user": "user:dex~alice"},
            [("user:dex~alice", "reader", _TABLE)],
            id="a-principal-is-the-one-user-it-is",
        ),
        pytest.param("alice", 400, "application/problem+json", {"detail": _NOT_A_PRINCIPAL}, [], id="a-bare-name-is-refused"),
        pytest.param("user:alice", 400, "application/problem+json", {"detail": _NOT_A_PRINCIPAL}, [], id="a-user-id-naming-no-principal-is-refused"),
        pytest.param("okta~alice", 400, "application/problem+json", {"detail": _NO_ISSUER_NAMES}, [], id="a-principal-no-configured-issuer-names-is-refused"),
    ],
)
def test_a_seeded_tuple_names_a_principal_and_a_bare_name_is_refused(
    catalog: tuple[TestClient, Any], dex_issuer: Any, user: str, status: int, media: str, answer: dict[str, str], written: list[tuple[str, str, str]]
) -> None:
    """The door every seed writes its grants through ([[LH-063]]): a grant names a principal, `<idp-id>~<subject>`, and is
    stored as the one OpenFGA user it is; a name no identity provider vouches for is refused before anything is written."""
    client, store = catalog
    before = store.tuples()
    admin = dex_issuer.mint(_PERSON_ID, connector="corp", audience="lance-catalog", federated=True)

    answered = client.post(
        "/management/v1/access/tuples", json={"user": user, "relation": "reader", "object": _TABLE}, headers={"Authorization": f"Bearer {admin}"}
    )

    body = answered.json()
    assert (answered.status_code, answered.headers["content-type"], {key: body.get(key) for key in answer}, sorted(store.tuples() - before)) == (
        status,
        media,
        answer,
        written,
    )


@pytest.mark.parametrize(
    ("caller", "status"),
    [
        pytest.param("granted-person-by-oid", 200, id="the-first-subject-claim-the-token-carries-names-them"),
        pytest.param("not-a-string-claim", 200, id="a-subject-claim-that-is-no-string-yields-to-the-next"),
        pytest.param("granted-client", 200, id="a-client-signed-in-for-itself-is-its-issuers-client-principal"),
        pytest.param("sub-equal-to-azp", 403, id="a-person-whose-sub-is-their-clients-id-stays-a-person"),
        pytest.param("partner-person", 200, id="a-person-at-a-second-issuer-is-its-idp-id-and-their-subject"),
        pytest.param("partner-marked-client", 200, id="a-client-a-second-issuer-marks-is-that-issuers-client"),
        pytest.param("partner-marked-naming-no-client", 401, id="a-marked-token-naming-no-client-is-refused"),
        pytest.param("ops-marked-client", 200, id="a-mark-with-no-value-is-a-claim-present"),
    ],
)
def test_a_person_at_any_openid_provider_is_its_idp_id_and_their_subject_and_their_tuples_alone_authorize_them(
    oidc_catalog: tuple[TestClient, Any], oidc_issuer: Any, partner_issuer: Any, ops_issuer: Any, caller: str, status: int
) -> None:
    """[[XC-214]], ADR 0208: OpenID Connect Core 1.0 § 2 makes `sub` unique and never reassigned within its issuer, so the
    issuer's idp id and that subject name one person whatever the provider; a deployment may name the claims read before
    it. Each issuer names its people and its clients under idp ids of its own, so one client id at two issuers is two
    machines, and a person at the second issuer whose token names its client in `azp` and a type other than the mark's
    value is a person."""
    client, _ = oidc_catalog
    token = {
        "granted-person-by-oid": lambda: oidc_issuer.mint("pairwise-7f3e", audience="lance-catalog", oid=_OIDC_SUBJECT),
        "not-a-string-claim": lambda: oidc_issuer.mint(_OIDC_SUBJECT, audience="lance-catalog", oid=248289761001),
        "granted-client": lambda: oidc_issuer.mint_client(_CLIENT_ID, audience="lance-catalog"),
        "sub-equal-to-azp": lambda: oidc_issuer.mint(_CLIENT_ID, audience="lance-catalog", azp=_CLIENT_ID),
        "partner-person": lambda: partner_issuer.mint(_PARTNER_SUBJECT, audience="lance-catalog", azp="rask-console", idtyp="user"),
        "partner-marked-client": lambda: partner_issuer.mint("0c9b1e5a-service-principal-object", audience="lance-catalog", azp=_CLIENT_ID, idtyp="app"),
        "partner-marked-naming-no-client": lambda: partner_issuer.mint("0c9b1e5a-service-principal-object", audience="lance-catalog", idtyp="app"),
        "ops-marked-client": lambda: ops_issuer.mint("5d2f8a1b-service-account-user", audience="lance-catalog", azp=_CLIENT_ID, client_id=_CLIENT_ID),
    }[caller]()

    answered = _describe(client, token)

    assert answered.status_code == status, answered.text
