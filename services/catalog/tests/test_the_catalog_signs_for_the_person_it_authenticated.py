"""The catalog signs its events as itself and declares the person it authenticated, whose credential it does not hold.

An announcement is signed after its Lance commit, so a catalog without its key refuses the write before it commits. An
event the bus did not take is a row the catalog owes it, already signed, which the relay verifies and sends as written.
"""

import json
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Final

import httpx
import lance
import psycopg
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance_namespace import (
    CreateNamespaceRequest,
    CreateTableRequest,
    DescribeTableRequest,
    NamespaceNotFoundError,
    TableNotFoundError,
    connect,
)

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.events.control_events import CONTROL_TOPIC, CatalogControlEvent
from lakehouse.events.signing import SIGNATURE_FACET, RefusalReason, SignatureError, verify_control_signature, verify_signature
from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.governed.machine_identity import ServicePrincipal
from lakehouse.governed.oidc import IDToken
from lakehouse.governed.principal import Principal
from lakehouse.governed.signing_key import signing_key_name
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.bus_double import BusDouble, session_holding
from tests.exported_points import Exported
from tests.postgres_server import PostgresDatabase
from tests.secret_store_double import SecretStoreDouble
from tests.traces import trace_id_of


#: The principal of the catalog's service account, which it signs as.
CATALOG_ACCOUNT = "system:serviceaccount:default:rask-sa-catalog"
CATALOG = f"kubernetes~{CATALOG_ACCOUNT}"
#: That principal as an OpenFGA user, which a control event names as its actor. A user id holds one `:` only.
CATALOG_USER = "user:kubernetes~system%3Aserviceaccount%3Adefault%3Arask-sa-catalog"
#: The principal of a person who signed in with a password.
PERSON = "dex~08a8684b-db88-4b73-90a9-3cd1661f5466"
#: That person as an OpenFGA user.
PERSON_USER = "user:dex~08a8684b-db88-4b73-90a9-3cd1661f5466"
ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}
LINEAGE_TOPIC = "lineage.events.v1"


def _person(key: str) -> PersonPrincipal:
    """The verified caller `key` names."""
    principal = Principal.parse(key)
    return PersonPrincipal(principal=principal, claims=IDToken(iss="https://dex", sub=principal.subject, aud="lance", exp=1, iat=1))


class _Published:
    """The public keys one identity publishes."""

    def __init__(self, *keys: str) -> None:
        self._keys = keys

    def published(self, identity: str) -> Sequence[str]:
        return self._keys

    def refresh(self, identity: str) -> Sequence[str]:
        return self._keys


def _rows(count: int = 3) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(range(count), pa.int64())}))


def _on(bus: BusDouble, topic: str) -> list[dict[str, Any]]:
    """The events the catalog published on `topic`."""
    return [sent.event for sent in bus.sent if sent.topic == topic]


def _control_verdict(event: dict[str, Any], public: str) -> tuple[str, str | None] | RefusalReason:
    """Who signed a control event and for whom, or why a reader holding the catalog's public key refuses it."""
    try:
        verified = verify_control_signature(event, source=_Published(public), signers=frozenset({CATALOG}), delegators=frozenset({CATALOG}))
    except SignatureError as exc:
        return exc.reason
    return verified.identity, verified.on_behalf_of


type Boot = Callable[[httpx.Response, httpx.Response | None, object], TestClient]


@pytest.fixture
def bus() -> BusDouble:
    """The connection to the bus the booted catalog publishes on."""
    return BusDouble()


@pytest.fixture
def boot(  # noqa: PLR0913 — the fixtures a booted, signing catalog stands on
    tmp_path: Path, two_stores: Any, secret_store: SecretStoreDouble, bus: BusDouble, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Boot]:
    """Boot the catalog with signing configured: `boot(seed, keys, token)` answers the running client.

    `keys` is None where the catalog never reads a published list, because the store does not serve its seed. `token` is
    the caller, or None for a write nobody authenticated. The relay publishes what is owed at once.
    """
    projected = tmp_path / "projected-rask-object-store-token"
    projected.write_text("projected-for-rask-object-store")
    env = {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path / "warehouse"),
        "LANCE_S3_WEB_IDENTITY_TOKEN_FILE": str(projected),
        "LANCE_S3_STS_ENDPOINT": two_stores.url,
        "LANCE_S3_ASSUME_ROLE_ARN": two_stores.role_on(two_stores.estate_bucket),
        "RASK_SIGNING_IDENTITY": CATALOG,
        "LANCE_LINEAGE_EMIT_ENABLED": "true",
        "LANCE_CONTROL_EMIT_ENABLED": "true",
        "RASK_BUS_URL": "nats://bus.test:4222",
        "RASK_BUS_USER": "catalog",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LANCE_S3_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("LANCE_S3_SECRET_ACCESS_KEY", raising=False)
    from catalog import main
    from catalog.api.dependencies import get_namespace, get_storage_options
    from catalog.api.security import CurrentToken
    from catalog.core.config import get_settings

    monkeypatch.setattr(main, "bus_session", session_holding(bus))
    monkeypatch.setattr("catalog.api.events_relay.GRACE_SECONDS", 0)
    get_settings.cache_clear()
    with ExitStack() as stack:

        def _boot(seed: httpx.Response, keys: httpx.Response | None, token: object) -> TestClient:
            secret_store.hold(f"signing-key-{signing_key_name(CATALOG)}", seed)
            if keys is not None:
                secret_store.hold(f"signing-public-{signing_key_name(CATALOG)}", keys)
            # The key every announcement's run id is derived under, read from the same store.
            secret_store.hold("commit-id-key", {"key": "ab" * 32})
            namespace = connect("dir", {"root": str(tmp_path / "warehouse")})
            main.app.dependency_overrides[get_namespace] = lambda: namespace
            main.app.dependency_overrides[get_storage_options] = lambda: StorageOptions()
            main.app.dependency_overrides[CurrentToken.__metadata__[0].dependency] = lambda: token
            stack.callback(main.app.dependency_overrides.clear)
            return stack.enter_context(TestClient(main.app))

        yield _boot
    get_settings.cache_clear()


#: The caller's own trace, which every record the request causes must name.
_TRACE: Final = "4bf92f3577b34da6a3ce929d0e0e4736"
_TRACED: Final = {"traceparent": f"00-{_TRACE}-00f067aa0ba902b7-01"}


def _write_a_table_and_a_row(client: TestClient) -> None:
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    assert client.post("/v1/table/lance_catalog$db$t/create", content=_rows(0), headers=ARROW_STREAM).status_code == 200
    assert client.post("/v1/table/lance_catalog$db$t/insert", content=_rows(), headers=ARROW_STREAM).status_code == 200


@pytest.mark.parametrize(
    ("caller", "on_behalf_of", "actor"),
    [
        pytest.param(_person(PERSON), PERSON, PERSON_USER, id="a-person-the-catalog-authenticated"),
        pytest.param(ServicePrincipal.for_account(CATALOG_ACCOUNT), None, CATALOG_USER, id="the-catalog-itself"),
    ],
)
def test_every_event_a_write_causes_is_signed_as_the_catalog_for_the_subject_it_authenticated(
    boot: Boot, bus: BusDouble, event_signer: Any, caller: PersonPrincipal | ServicePrincipal, on_behalf_of: str | None, actor: str
) -> None:
    pair = event_signer(CATALOG)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), caller)

    _write_a_table_and_a_row(client)

    lineage = _on(bus, LINEAGE_TOPIC)
    shapes = {"DatasetEvent" if "dataset" in event and "run" not in event else "RunEvent" for event in lineage}
    verified = [verify_signature(event, source=_Published(pair.public), signers=frozenset({CATALOG}), delegators=frozenset({CATALOG})) for event in lineage]
    assert shapes == {"DatasetEvent", "RunEvent"}, f"the writes did not announce both event shapes: {sorted(shapes)}"
    assert {(v.identity, v.on_behalf_of) for v in verified} == {(CATALOG, on_behalf_of)}
    # A control event names its actor even where that is the catalog itself.
    assert {event["action"]: _control_verdict(event, pair.public) for event in _on(bus, CONTROL_TOPIC)} == {
        "namespace_created": (CATALOG, actor),
        "table_created": (CATALOG, actor),
    }


def test_a_write_nobody_authenticated_is_announced_unsigned_and_its_control_events_signed_as_the_catalog(
    boot: Boot, bus: BusDouble, event_signer: Any, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lineage event with no author cannot be signed so that it verifies. It is not owed as a row either, since the relay
    would refuse it. Provenance the database does not take is counted.
    """
    from catalog.services import owed_publisher

    exported = Exported()
    monkeypatch.setattr(owed_publisher, "_provenance_unrecorded", exported.meter.create_counter("catalog.provenance.unrecorded"))
    pair = event_signer(CATALOG)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), None)
    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        superuser.execute("REVOKE INSERT ON rask.provenance FROM rask_catalog")

    _write_a_table_and_a_row(client)
    assert client.post("/v1/table/lance_catalog$db$t/drop", json={}).status_code == 200

    lineage = _on(bus, LINEAGE_TOPIC)
    unsigned = [event for event in lineage if SIGNATURE_FACET not in (event.get("run") or event["dataset"])["facets"]]
    assert lineage, "nothing was announced"
    assert unsigned == lineage, "an event with no author was signed, and a signature on it could never verify"
    assert any(event["dataset"]["facets"]["rask_lance"]["operation"] == "drop_table" for event in lineage if "dataset" in event), "the drop was not announced"
    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        filed = superuser.execute("SELECT count(*) FROM rask.events_owed WHERE topic = 'lineage'").fetchone()
    assert filed == (0,), "an unsigned marker was filed as a row the relay could never verify"
    # The create's and the insert's. A drop has no version to record.
    assert exported.points("catalog.provenance.unrecorded") == [({}, 2)]
    assert {event["action"]: _control_verdict(event, pair.public) for event in _on(bus, CONTROL_TOPIC)} == {
        "namespace_created": (CATALOG, None),
        "table_created": (CATALOG, None),
        "table_dropped": (CATALOG, None),
    }


def test_a_control_event_the_catalog_announced_reaches_the_feed_of_the_replica_following_the_topic(
    boot: Boot, bus: BusDouble, event_signer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replica reads the event off the topic's stream and serves it only once its signature verifies."""
    for name, value in {
        "RASK_SIGNATURE_DOORS": "enforce",
        "RASK_EVENT_SIGNERS": [CATALOG],
        "RASK_EVENT_DELEGATORS": [CATALOG],
        "RASK_CONTROL_SIGNER_ROLES": {"catalog": [CATALOG]},
    }.items():
        monkeypatch.setenv(name, value if isinstance(value, str) else json.dumps(value))
    pair = event_signer(CATALOG)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), _person(PERSON))
    _write_a_table_and_a_row(client)
    announced = [sent.envelope for sent in bus.sent if sent.topic == CONTROL_TOPIC]
    portal = client.portal
    assert portal is not None, "the catalog's lifespan is not running, so it follows nothing"

    for envelope in announced:
        portal.call(bus.broadcast, CONTROL_TOPIC, envelope)

    assert [event["action"] for event in client.get("/management/v1/events").json()["events"]] == ["namespace_created", "table_created"]


def test_every_event_and_commit_a_write_causes_carries_the_trace_of_the_request_that_caused_it(
    boot: Boot, bus: BusDouble, event_signer: Any, tmp_path: Path
) -> None:
    """The trace is the one id that joins a request to what it caused. A commit records it as `rask.traceparent`, so that an
    announcement that was lost can be made again under it.
    """
    pair = event_signer(CATALOG)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), _person(PERSON))

    assert client.post("/v1/namespace/lance_catalog$db/create", json={}, headers=_TRACED).status_code == 200
    assert client.post("/v1/table/lance_catalog$db$t/create", content=_rows(0), headers=ARROW_STREAM | _TRACED).status_code == 200
    assert client.post("/v1/table/lance_catalog$db$t/insert", content=_rows(), headers=ARROW_STREAM | _TRACED).status_code == 200

    table = connect("dir", {"root": str(tmp_path / "warehouse")}).describe_table(
        DescribeTableRequest(id=["lance_catalog", "db", "t"], load_detailed_metadata=True)
    )
    dataset = lance.dataset(str(table.location))
    transactions = {version: dataset.read_transaction(version) for version in (1, 2)}
    commits = {version: (t.transaction_properties or {}).get("rask.traceparent") if t is not None else None for version, t in transactions.items()}
    assert {(sent.topic, trace_id_of(sent.envelope["traceparent"])) for sent in bus.sent} == {(LINEAGE_TOPIC, _TRACE), (CONTROL_TOPIC, _TRACE)}
    assert {version: trace_id_of(traceparent) if traceparent else None for version, traceparent in commits.items()} == {1: _TRACE, 2: _TRACE}


def _relayed(client: TestClient) -> Any:
    """One tick of the relay, on the catalog's own loop as its timer runs it."""
    from catalog import main
    from catalog.api import events_relay
    from catalog.api.ticks import Tick
    from catalog.core.config import get_settings

    assert client.portal is not None, "the catalog's lifespan is not running, so its relay has nothing to tick with"
    return client.portal.call(events_relay.tick, Tick(main.app, get_settings()))


def test_a_change_whose_event_the_bus_did_not_take_reaches_it_as_the_catalog_signed_it_when_the_relay_runs(
    boot: Boot, bus: BusDouble, event_signer: Any
) -> None:
    """A policy's event is owed in the policy's own transaction. A namespace's and a commit's are owed right after the change
    in the store. The relay sends all of them in the order they were written, each under its own id.
    """
    pair = event_signer(CATALOG)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), _person(PERSON))
    bus.failing = TimeoutError("the bus did not answer")
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}, headers=_TRACED).status_code == 200
    assert client.post("/management/v1/namespace/lance_catalog$db/policy/set", json={"retain_versions": 3}, headers=_TRACED).status_code == 200
    assert client.post("/v1/table/lance_catalog$db$t/create", content=_rows(), headers=ARROW_STREAM | _TRACED).status_code == 200
    bus.failing = None

    tick = _relayed(client)

    assert [(event["action"], _control_verdict(event, pair.public)) for event in _on(bus, CONTROL_TOPIC)] == [
        ("namespace_created", (CATALOG, PERSON_USER)),
        ("policy_set", (CATALOG, PERSON_USER)),
        ("table_created", (CATALOG, PERSON_USER)),
    ]
    announced = _on(bus, LINEAGE_TOPIC)
    verified = [verify_signature(event, source=_Published(pair.public), signers=frozenset({CATALOG}), delegators=frozenset({CATALOG})) for event in announced]
    assert [(event["run"]["facets"]["rask_lance"]["operation"], v.identity, v.on_behalf_of) for event, v in zip(announced, verified, strict=True)] == [
        ("create_table", CATALOG, PERSON)
    ]
    assert [sent.message_id for sent in bus.sent] == [sent.envelope["id"] for sent in bus.sent]
    assert (tick.sent, tick.refused, tick.backlog.owed if tick.backlog else None) == (4, 0, 0), tick
    # The trace is the request's, where the relay's tick has one of its own.
    assert [trace_id_of(sent.envelope["traceparent"]) for sent in bus.sent] == [_TRACE] * 4


#: Another identity the estate lists as a signer, which may not sign for the catalog.
MAINTENANCE = "kubernetes~system:serviceaccount:default:rask-sa-maintenance"


def _arranged_row(database_url: str, event: dict[str, Any], *, under: str | None = None) -> str:
    """Write `event` straight into the table of events owed, under its own id or `under`, and answer the row's id."""
    from lakehouse.events.cloud_events import control_envelope, lineage_envelope
    from lakehouse.events.owed_rows import owed_body

    topic = "lineage" if "eventTime" in event else "control"
    envelope = lineage_envelope(event) if topic == "lineage" else control_envelope(event)
    with psycopg.connect(database_url, autocommit=True) as superuser:
        superuser.execute(
            "INSERT INTO rask.events_owed (event_id, topic, body, state) VALUES (%s, %s, %s, 'owed')", (under or envelope.id, topic, owed_body(envelope))
        )
    return str(under or envelope.id)


def _forged(case: str, pair: Any, other: Any) -> dict[str, Any]:  # noqa: ANN401 — the root conftest's EventSigner
    """An event naming the person, forged as `case` says. A replay is a genuine event under another row's id."""
    if case == "a-marker-another-signer":
        from datetime import UTC, datetime

        from catalog.core.lineage_emit import build_write_event

        marker = build_write_event(
            table_id="lance_catalog$db$t",
            namespace="lance-namespace://localhost/api/catalog",
            author=PERSON_USER,
            version=None,
            operation="drop_table",
            run_id=str(uuid.uuid4()),
            event_time=datetime.now(UTC).isoformat(),
            job_namespace="lance-catalog",
        )
        return other.sign(marker, on_behalf_of=PERSON_USER)
    event = CatalogControlEvent(action="namespace_created", object_type="namespace", object_id=f"namespace:{uuid.uuid4()}", actor=PERSON_USER).model_dump(
        mode="json"
    )
    match case:
        case "unsigned":
            return event
        case "another-signer":
            return other.sign_control(event, on_behalf_of=PERSON_USER)
        case "replayed-under-another-id":
            return pair.sign_control(event, on_behalf_of=PERSON_USER)
        case _:
            return {**pair.sign_control(event, on_behalf_of=PERSON_USER), "object_id": f"namespace:{uuid.uuid4()}"}


@pytest.mark.parametrize("case", ["unsigned", "another-signer", "altered", "replayed-under-another-id", "a-marker-another-signer", "keys-unreadable"])
def test_the_relay_publishes_only_rows_this_catalog_signed(  # noqa: PLR0913 — the booted catalog, its database and the case
    boot: Boot, bus: BusDouble, event_signer: Any, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A row does not prove who wrote it. One the catalog did not sign is refused and listed, and the genuine row behind it
    is still sent. While the catalog's published keys cannot be read, the pass stops and refuses nothing.
    """
    from catalog import main
    from lakehouse.events.published_keys import PublishedKeys

    pair = event_signer(CATALOG)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), _person(PERSON))
    under = str(uuid.uuid4()) if case == "replayed-under-another-id" else None
    forged = None if case == "keys-unreadable" else _arranged_row(catalog_database.url, _forged(case, pair, event_signer(MAINTENANCE)), under=under)
    bus.failing = TimeoutError("the bus did not answer")
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    bus.failing = None
    if forged is None:
        readable = main.app.state.published_keys
        monkeypatch.setattr(main.app.state, "published_keys", PublishedKeys(lambda _identity: {}))
        stopped = _relayed(client)
        assert (stopped.stopped, stopped.refused, bus.sent) == (True, 0, []), stopped
        monkeypatch.setattr(main.app.state, "published_keys", readable)

    tick = _relayed(client)

    refused = client.get("/management/v1/events-owed/refused").json()["events"]
    assert [event["action"] for event in _on(bus, CONTROL_TOPIC)] == ["namespace_created"]
    assert [event["event_id"] for event in _on(bus, CONTROL_TOPIC)] != [forged]
    assert [sent.message_id for sent in bus.sent if sent.message_id == forged] == []
    assert [(event["event_id"], event["refusal"].split(":")[0]) for event in refused] == (
        [] if forged is None else [(forged, "identity" if under else "signature")]
    )
    assert tick.sent == 1, tick


def test_a_row_backed_change_whose_event_cannot_be_signed_is_refused_and_not_made(boot: Boot, event_signer: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The key is lost after the check at the start of the request let the write through. The change and its event are one
    transaction, so neither is made.
    """
    from catalog import main
    from lakehouse.governed.signing_key import SIGNING_STATE, SigningKeyUnavailableError

    pair = event_signer(CATALOG)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), _person(PERSON))
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200

    def lost() -> Any:  # noqa: ANN401 — the holder's key, which it no longer holds
        raise SigningKeyUnavailableError("the catalog's signing key was withdrawn")

    monkeypatch.setattr(getattr(main.app.state, SIGNING_STATE), "key", lost)

    answered = client.post("/management/v1/namespace/lance_catalog$db/policy/set", json={"retain_versions": 3})

    assert (answered.status_code, answered.json().get("code")) == (503, 17), answered.text
    assert client.post("/management/v1/namespace/lance_catalog$db/policy/describe", json={}).json()["set"] is False


def test_the_catalogs_readiness_shows_the_state_of_the_connection_it_publishes_on(boot: Boot, event_signer: Any) -> None:
    """No server exists at the bus address the catalog is given here, and the connection it holds is up."""
    pair = event_signer(CATALOG)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), _person(PERSON))

    deadline = time.monotonic() + 10
    while (readiness := client.get("/readyz")).json()["components"].get("bus") != "healthy" and time.monotonic() < deadline:
        time.sleep(0.05)

    assert readiness.json()["components"].get("bus") == "healthy", readiness.text


def _made_natively(root: Path, table: list[str], database_url: str) -> None:
    """Make `table` and its namespace in the store directly, so that nothing is announced."""
    namespace = connect("dir", {"root": str(root)})
    namespace.create_namespace(CreateNamespaceRequest(id=table[:-1]))
    namespace.create_table(CreateTableRequest(id=table), _rows())
    # Every table the catalog makes has a row with its uuid, which a write records under.
    location = str(namespace.describe_table(DescribeTableRequest(id=table)).location)
    seeding.put_table(database_url, str(uuid.uuid4()), name="$".join(table), location=location, laid_out=False)


def _version(root: Path, table: list[str]) -> int | None:
    """The version `table` is at in the store, or None when it does not exist.

    A boot task writes the root's `__manifest` in the background. Until it has, the namespace is reported missing.
    """
    try:
        return connect("dir", {"root": str(root)}).describe_table(DescribeTableRequest(id=table, load_detailed_metadata=True)).version
    except TableNotFoundError, NamespaceNotFoundError:
        return None


@pytest.mark.parametrize(
    ("method", "door", "table", "answer", "version"),
    [
        pytest.param("POST", "/v1/namespace/lance_catalog$fresh/create", ["lance_catalog", "fresh", "t"], (503, 17), None, id="a-namespace-it-would-announce"),
        pytest.param(
            "POST",
            "/v1/namespace/lance_catalog$describe%3F/create",
            ["lance_catalog", "describe?", "t"],
            (503, 17),
            None,
            id="a-namespace-whose-name-holds-a-question-mark",
        ),
        pytest.param("POST", "/v1/table/lance_catalog$db$t/insert", ["lance_catalog", "db", "t"], (503, 17), 1, id="an-insert-it-would-announce"),
        # A DELETE is a write, though this project is named like a read action.
        pytest.param("DELETE", "/management/v1/projects/list", ["list", "t"], (503, 17), None, id="a-delete-of-an-object-named-like-a-read"),
    ],
)
def test_a_catalog_without_its_key_takes_no_write(  # noqa: PLR0913 — the door and its expected answer, by case
    boot: Boot,
    bus: BusDouble,
    tmp_path: Path,
    method: str,
    door: str,
    table: list[str],
    answer: tuple[int, int],
    version: int | None,
    catalog_database: PostgresDatabase,
) -> None:
    """Each write is refused before it commits, since the catalog could not announce it."""
    client = boot(httpx.Response(500), None, _person(PERSON))
    if version is not None:
        _made_natively(tmp_path / "warehouse", table, catalog_database.url)

    written = client.post(door, content=_rows(), headers=ARROW_STREAM) if door.endswith("/insert") else client.request(method, door, json={})
    readiness = client.get("/readyz")
    _relayed(client)

    assert (written.status_code, written.json().get("code")) == answer, written.text
    assert _version(tmp_path / "warehouse", table) == version
    # Nothing from the request and nothing from the relay.
    assert bus.sent == [], f"a catalog without its key announced {len(bus.sent)} events"
    assert (readiness.status_code, sorted(readiness.json()["components"])) == (503, ["bus", "database", "namespace", "secret-store", "signing", "store"])


def _maintenances(case: str, maintenance: Any) -> dict[str, Any]:  # noqa: ANN401 — the root conftest's EventSigner
    """An event maintenance signed as itself: its purge's, a pass's run report, or a catalog action it may not sign."""
    from datetime import UTC, datetime

    from maintenance.core.lineage_emit import build_maintenance_event
    from maintenance.services.purge import ACTOR

    match case:
        case "its-purge":
            purged = CatalogControlEvent(action="table_purged", object_type="table", object_id=f"table:{uuid.uuid4()}", actor=ACTOR)
            return maintenance.sign_control(purged.model_dump(mode="json"))
        case "its-run-report":
            report = build_maintenance_event(
                table_id="lance_catalog$db$t",
                namespace="lance-namespace://localhost/api/catalog",
                job_namespace="lance",
                run_id=str(uuid.uuid4()),
                event_time=datetime.now(UTC).isoformat(),
                author=MAINTENANCE,
            )
            return maintenance.sign(report)
        case _:
            created = CatalogControlEvent(action="namespace_created", object_type="namespace", object_id=f"namespace:{uuid.uuid4()}", actor=ACTOR)
            return maintenance.sign_control(created.model_dump(mode="json"))


@pytest.mark.parametrize(("case", "published"), [("its-purge", True), ("its-run-report", True), ("a-catalog-action", False)])
def test_the_relay_publishes_a_row_maintenance_signed_only_for_what_its_role_may_say(  # noqa: PLR0913 — the booted catalog, its database and the case
    boot: Boot,
    bus: BusDouble,
    event_signer: Any,
    secret_store: SecretStoreDouble,
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    published: bool,
) -> None:
    """Maintenance writes the events it signed as rows, and the catalog's relay sends them for it."""
    monkeypatch.setenv("RASK_CONTROL_SIGNER_ROLES", json.dumps({"catalog": [CATALOG], "maintenance": [MAINTENANCE]}))
    pair, maintenance = event_signer(CATALOG), event_signer(MAINTENANCE)
    if published:  # a refused signer is refused by its role, before its keys are read
        secret_store.hold(f"signing-public-{signing_key_name(MAINTENANCE)}", SecretStoreDouble.held({"keys": maintenance.public}))
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}), _person(PERSON))
    owed = _arranged_row(catalog_database.url, _maintenances(case, maintenance))

    tick = _relayed(client)

    refused = [event["event_id"] for event in client.get("/management/v1/events-owed/refused").json()["events"]]
    sent = [sent.message_id for sent in bus.sent]
    assert (sent, refused, tick.sent) == (([owed], [], 1) if published else ([], [owed], 0)), tick
