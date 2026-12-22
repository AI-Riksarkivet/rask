"""The bus permission table grants each service exactly what its pods are configured to do.

A missing grant fails quietly: a refused pull is asked again for as long as the pod runs, a publish with no inbox times out,
and the pod stays Ready. A service holds no bus credential. It connects as a session user, by its pod's ServiceAccount
token, and a signer checks that token against the same table.
"""

import json
import posixpath
import re
import subprocess
from collections import defaultdict

import pytest

from catalog.api import control_lane
from catalog.api.v1.endpoints import commit_events
from lakehouse.events.bus import BusSettings
from lakehouse.events.control_events import CONTROL_TOPIC
from maintenance.services import queue_wire
from tests.chart import chart_render
from tests.chart.chart_render import DEFAULT_ARGS, OIDC_ARGS, render
from tests.chart.test_no_chart_owned_manifest_renders_a_null import _overlays


_POLICY_PATH = re.compile(r'path "[^"/]+/data/([^"]+)"')
#: The JetStream API call that reads one stored message of a stream, before the stream's name.
_READ_BACK = "$JS.API.STREAM.MSG.GET."
#: The JetStream API call that answers a stream's state, its first and last sequence among it, before the stream's name.
_STATE = "$JS.API.STREAM.INFO."
#: The JetStream API call that reads a stream's messages in batches, before the stream's name.
_BATCHED = "$JS.API.DIRECT.GET."
#: The call a user pulls a durable consumer with, and the subject it settles each delivery on, before `<stream>.<consumer>`.
_PULL = "$JS.API.CONSUMER.MSG.NEXT."
_SETTLE = "$JS.ACK."
#: The call that creates a consumer, before the stream's name, and the subject a consumer's flow control is answered on.
_CREATE = "$JS.API.CONSUMER.CREATE."
_FLOW = "$JS.FC."
#: The stream Job's own user, the one that declares every durable consumer.
_ADMIN = "admin"
#: The consumers maintenance's worker pulls on the work queue's connection.
_WORKERS = frozenset(
    {
        (queue_wire.TASKS_STREAM, queue_wire.TASK_CONSUMER),
        (queue_wire.SCHEDULES_STREAM, queue_wire.DUE_CONSUMER),
        (queue_wire.STORE_EVENTS_STREAM, queue_wire.STORE_EVENTS_CONSUMER),
        (queue_wire.ARRIVALS_STREAM, queue_wire.ARRIVALS_CONSUMER),
    }
)
#: Renders whose services publish or read something other than the deployed overlays' do.
_OTHER_PUBLISHERS = [
    ("no-write-event-lane", (*DEFAULT_ARGS, "--set", "maintenance.arrivalEnabled=false")),
    ("no-control-lane", (*DEFAULT_ARGS, "--set", "catalog.controlEmit=false")),
    ("production", chart_render.PROD_ARGS),
]

type Users = dict[str, tuple[frozenset[str], frozenset[str]]]


def _configured_to_publish(env: dict[str, str]) -> set[str]:
    """The topics a pod's environment has its service publish."""
    topics: set[str] = set()
    if env.get("LANCE_LINEAGE_EMIT_ENABLED") == "true":
        topics.add(env["RASK_LINEAGE_TOPIC"])
    if env.get("MAINTENANCE_LINEAGE_EMIT_ENABLED") == "true":
        topics.add(env["RASK_LINEAGE_TOPIC"])
    if "true" in (env.get("LANCE_CONTROL_EMIT_ENABLED"), env.get("MAINTENANCE_CONTROL_EMIT_ENABLED")):
        topics.add(CONTROL_TOPIC)
    return topics


def _session_problems(doc: dict, container: dict, user: str, sessions: dict, token: str = "RASK_BUS_TOKEN_FILE") -> list[str]:
    """What would keep a pod from connecting as the session user `user`, or what bus credential it holds.

    The variable `token` names the file of the token it presents. A service renews its session by the length it is told,
    so that must be the length the signer grants.
    """
    workload = f"{doc['kind']}/{doc['metadata']['name']}"
    pod = (chart_render.pod_template(doc) or {})["spec"]
    env = chart_render.env_of(container)
    row = (sessions.get("users") or {}).get(user)
    account = f"system:serviceaccount:default:{pod.get('serviceAccountName')}"
    if row is None:
        return [f"{workload} connects to the bus as {user}, which the signer's table does not admit as a session user"]
    problems = [] if row["serviceAccount"] == account else [f"{workload} runs as {account}, and the signer admits {user} only to {row['serviceAccount']}"]
    projected = {
        posixpath.join(m["mountPath"], src["serviceAccountToken"]["path"]): src["serviceAccountToken"].get("audience")
        for v in pod.get("volumes") or []
        for m in container.get("volumeMounts") or []
        if m["name"] == v["name"] and "projected" in v
        for src in v["projected"]["sources"]
        if "serviceAccountToken" in src
    }
    if projected.get(env.get(token, "")) != sessions["audience"]:
        problems.append(f"{workload} presents {env.get(token)}, which is no token it projects for the bus's audience {sessions['audience']}")
    if token == "RASK_BUS_TOKEN_FILE" and env.get("RASK_BUS_SESSION_SECONDS") != str(sessions["sessionSeconds"]):
        problems.append(f"{workload} is told its session lasts {env.get('RASK_BUS_SESSION_SECONDS')} s, and the signer grants {sessions['sessionSeconds']} s")
    secrets = {v["name"] for v in pod.get("volumes") or [] if "secret" in v and "nats" in v["secret"]["secretName"]}
    if mounted := sorted(m["name"] for m in container.get("volumeMounts") or [] if m["name"] in secrets):
        problems.append(f"{workload} mounts the bus Secret {mounted}, and a session user holds no bus credential")
    return problems


def _own_connection_problems(docs: tuple[dict, ...], users: Users, streams: dict[str, str]) -> list[str]:
    """What is wrong with each service's connection to the bus, or with what its user may publish.

    A service believes a duplicate acknowledgement only after reading the stored message back, so its user may read exactly
    the streams that take what it publishes.
    """
    sessions = chart_render.bus_sessions(docs)
    problems: list[str] = []
    configured: dict[str, set[str]] = defaultdict(set)
    for doc in docs:
        if chart_render.pod_template(doc) is None:
            continue
        for container in (chart_render.pod_template(doc) or {})["spec"]["containers"]:
            env = chart_render.env_of(container)
            workload = f"{doc['kind']}/{doc['metadata']['name']}"
            if "MAINTENANCE_NATS_URL" in env:
                problems += _session_problems(doc, container, queue_wire.BUS_USER, sessions)
            user = env.get("RASK_BUS_USER")
            if user is None:
                continue
            configured[user] |= _configured_to_publish(env)
            try:
                BusSettings.model_validate({k: v for k, v in env.items() if k.startswith("RASK_BUS_")})
            except ValueError as refused:
                problems.append(f"{workload} is named a bus its process refuses to connect to: {refused}")
            if user not in users:
                problems.append(f"{workload} connects to the bus as {user}, a user the render does not declare")
                continue
            problems += _session_problems(doc, container, user, sessions)
    for user, topics in sorted(configured.items()):
        if user not in users:
            continue
        publish, subscribe = users[user]
        if f"_INBOX_{user}.>" not in subscribe:
            problems.append(f"{user} may not receive the acknowledgement of a publish it makes on its own connection")
        overheard = sorted(
            other for other, (_, theirs) in users.items() if other != user and any(chart_render.captures(f"_INBOX_{user}.reply", s) for s in theirs)
        )
        if overheard:
            problems.append(f"{overheard} may read the replies to {user}'s own connection")
        stored = {topic for topic in publish if any(chart_render.captures(topic, subject) for subject in streams.values())}
        if stored != topics:
            problems.append(f"{user} may publish {sorted(stored)} on its own connection, and its pods are configured to publish {sorted(topics)}")
        taking = {stream for topic in topics for stream, subject in streams.items() if chart_render.captures(topic, subject)}
        read_back = {grant.removeprefix(_READ_BACK) for grant in publish if grant.startswith(_READ_BACK)}
        if read_back != taking:
            problems.append(f"{user} publishes into {sorted(taking)} on its own connection and may read a stored message back from {sorted(read_back)}")
    for user, (publish, _) in sorted(users.items()):
        if user not in configured and any(grant.startswith(_READ_BACK) for grant in publish):
            problems.append(f"{user} may read stored messages, and no service connects to the bus as it")
    return problems


def _named(docs: tuple[dict, ...], container_name: str) -> dict[str, str]:
    """The environment of the one container called `container_name`; empty when the render holds none."""
    found = [chart_render.env_of(container) for _, name, container in chart_render.containers(docs) if name == container_name]
    return found[0] if len(found) == 1 else {}


def _lane_problems(docs: tuple[dict, ...], users: Users) -> list[str]:
    """What is wrong with who may take deliveries: each declared consumer is its own service's alone, and only the stream
    Job's user may create one."""
    problems: list[str] = []
    declared = chart_render.bus_consumers(docs)
    for stream, name in sorted(declared):
        puller = queue_wire.BUS_USER if (stream, name) in _WORKERS else None
        if puller is None:
            problems.append(f"the stream Job declares {stream}/{name}, which no service is configured to pull")
            continue
        needed = {f"{_PULL}{stream}.{name}", f"{_SETTLE}{stream}.{name}.>"}
        holding = {user: sorted(needed & publish) for user, (publish, _) in users.items() if needed & publish}
        if holding != {puller: sorted(needed)}:
            problems.append(f"{stream}/{name} is pulled by {puller}, and its pull and settling are held by {holding}")
    for user, (publish, _) in sorted(users.items()):
        for grant in sorted(publish):
            for call in (_PULL, _SETTLE):
                if grant.startswith(call) and (stream_and_name := tuple(grant.removeprefix(call).removesuffix(".>").split(".", 1))) not in declared:
                    problems.append(f"{user} holds {grant}, for a consumer {stream_and_name} the render does not declare")
    problems += _stream_reader_problems(_named(docs, "catalog"), users)
    creating = {user: sorted(g for g in publish if g.startswith((_CREATE, _FLOW))) for user, (publish, _) in users.items() if user != _ADMIN}
    if creating := {user: grants for user, grants in creating.items() if grants}:
        problems.append(f"beside the stream Job's user, these may create a consumer or answer its flow control: {creating}")
    return problems


def _stream_reader_problems(catalog: dict[str, str], users: Users) -> list[str]:
    """What is wrong with who may read a stream by sequence, which is the catalog alone: the commit feed's stream always,
    and the control topic's where it follows that. A key-value bucket's reads are not judged."""
    reader = catalog.get("RASK_BUS_USER")
    reads = {commit_events.STREAM} | ({control_lane.STREAM} if catalog.get("LANCE_CONTROL_EMIT_ENABLED") == "true" else set())
    batched = {
        user: {grant.removeprefix(_BATCHED) for grant in publish if grant.startswith(_BATCHED) and not grant.startswith(f"{_BATCHED}KV_")}
        for user, (publish, _) in users.items()
    }
    expected = {reader: reads} if reader is not None else {}
    problems = []
    if (held := {user: streams for user, streams in batched.items() if streams}) != expected:
        problems.append(f"the users that may read a stream in batches are {held}, and the catalog ({reader}) serves {sorted(reads)}")
    publish = users.get(reader or "", (frozenset(), frozenset()))[0]
    if missing := sorted(call for stream in reads for call in (f"{_READ_BACK}{stream}", f"{_STATE}{stream}") if call not in publish):
        problems.append(f"{reader} reads {sorted(reads)} and may not ask their leader how far they go: it holds no {missing}")
    return problems


@pytest.mark.parametrize(("label", "overlay"), [*_overlays(), *_OTHER_PUBLISHERS], ids=lambda v: v if isinstance(v, str) else "")
def test_every_bus_user_may_do_what_its_service_is_configured_to_and_no_more(label: str, overlay: tuple[str, ...]) -> None:
    try:
        docs = render(*overlay, *OIDC_ARGS)
    except subprocess.CalledProcessError as exc:
        # A bare CalledProcessError shows the command line and none of helm's message.
        pytest.fail(f"the {label} overlay no longer renders:\n{(exc.stderr or exc.stdout or '').strip()[:800]}")
    users = chart_render.bus_users(docs)
    assert users, f"under the {label} overlay the render declares no bus user, so no service can connect"

    problems = _own_connection_problems(docs, users, chart_render.jetstream_streams(docs)) + _lane_problems(docs, users)
    rendered = json.dumps(docs)
    problems += [
        f"the render names nats-user-{user}, a credential no session user holds"
        for user in chart_render.bus_sessions(docs)["users"]
        if f"nats-user-{user}" in rendered
    ]

    assert not problems, f"under the {label} overlay a service would connect as nobody, or as a user that may not do its job:\n  " + "\n  ".join(problems)


def _fields(external_secret: dict) -> set[str]:
    """The fields an ExternalSecret fetches, each of which its template reads as `{{ .<secretKey> }}`."""
    return {item["secretKey"] for item in external_secret["spec"].get("data") or []}


def _granted(docs: tuple[dict, ...], policy: str) -> set[str]:
    """The store keys a policy the chart renders lets its holder read."""
    document = json.loads(chart_render.store_identities(docs).get(f"policy-{policy}.json", '{"path": {}}'))
    return {match.group(1) for path in document["path"] if (match := _POLICY_PATH.match(f'path "{path}"'))}


def _eso_reads(docs: tuple[dict, ...]) -> set[str]:
    """The store keys the dev OpenBao's policy lets the External Secrets Operator read."""
    [role] = [doc for doc in docs if doc.get("kind") == "SecretStore"]
    return _granted(docs, role["spec"]["provider"]["vault"]["auth"]["kubernetes"]["role"])


def _credential_mounts(docs: tuple[dict, ...]) -> dict[str, dict[str, str]]:
    """Each container mounting a NATS credential Secret the render does not create -> {mount path: Secret}."""
    rendered = {doc["metadata"]["name"] for doc in docs if doc.get("kind") == "Secret"}
    mounts: dict[str, dict[str, str]] = defaultdict(dict)
    for doc in docs:
        if doc.get("kind") not in {"Job", "Deployment", "StatefulSet"}:
            continue
        pod = doc["spec"]["template"]["spec"]
        secrets = {v["name"]: v["secret"]["secretName"] for v in pod.get("volumes") or [] if "secret" in v and v["secret"]["secretName"] not in rendered}
        for container in pod["containers"]:
            for mount in container.get("volumeMounts") or []:
                if mount["name"] in secrets and "nats" in secrets[mount["name"]]:
                    mounts[f"{doc['kind']}/{doc['metadata']['name']}/{container['name']}"][mount["mountPath"]] = secrets[mount["name"]]
    return mounts


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        pytest.param("rask", set(), id="rask-mounts-none"),
        pytest.param(
            "bus",
            {"Deployment/rask-nats-box/nats-box", "StatefulSet/rask-nats/nats", "StatefulSet/rask-nats/reloader", "Deployment/rask-nats-signer/signer"},
            id="the-fixture-bus-in-operator-mode",
        ),
    ],
)
def test_every_nats_credential_a_pod_mounts_is_a_file_an_external_secret_writes_from_the_store(release: str, expected: set[str]) -> None:
    """A pod whose mounted Secret nobody writes never starts, so each is written from keys the store holds and lets the
    External Secrets Operator read. The chart's own pods mount none: both phases of the stream Job connect as the session
    user `admin`."""
    rask = render(*DEFAULT_ARGS)
    seeded = {f"nats-user-{user}" for user in chart_render.nats_users(rask)} | {"nats-server", "nats-route", "nats-callout"}
    readable = _eso_reads(rask)
    docs = rask if release == "rask" else chart_render.render_fixture("nats", "--set", "nats.auth.server=true")
    written = {doc["spec"]["target"]["name"]: doc for doc in docs if doc.get("kind") == "ExternalSecret"}
    mounts = _credential_mounts(docs)

    assert set(mounts) == expected, f"the pods mounting a NATS credential are {sorted(mounts)}, not {sorted(expected)}"
    for pod, paths in mounts.items():
        for secret in paths.values():
            assert secret in written, f"{pod} mounts {secret}, which no ExternalSecret writes, so the pod never starts"
            spec = written[secret]["spec"]
            fetched = {item["remoteRef"]["key"] for item in spec.get("data") or []} | {item["extract"]["key"] for item in spec.get("dataFrom") or []}
            assert fetched <= seeded, f"{secret} is written from {sorted(fetched)}, a secret neither the seed nor an attesting operator provides"
            assert fetched <= readable, f"{secret} is written from {sorted(fetched - readable)}, which ESO may not read"
            template = json.dumps(spec["target"]["template"].get("data") or {})
            assert all(f"{{{{ .{field} }}}}" in template for field in _fields(written[secret])), f"{secret}'s template drops a field it fetches"

    if release == "rask":
        sessions = chart_render.bus_sessions(docs)
        jobs = [doc for doc in docs if doc.get("kind") == "Job" and "-nats-stream-" in doc["metadata"]["name"]]
        assert len(jobs) == 2, f"the stream Job renders {[j['metadata']['name'] for j in jobs]}, not its two phases"
        for job in jobs:
            [container] = job["spec"]["template"]["spec"]["containers"]
            assert not [v for v in job["spec"]["template"]["spec"]["volumes"] if "secret" in v], f"{job['metadata']['name']} mounts a Secret"
            script = container["command"][-1]
            problems = _session_problems(job, container, _ADMIN, sessions, token="BUS_TOKEN_FILE")
            assert not problems, f"{job['metadata']['name']}: {problems}"
            assert 'NATS_TOKEN=$(cat "$BUS_TOKEN_FILE") nats --server "$S" --connection-name admin' in script, (
                f"{job['metadata']['name']}'s nats CLI does not present its token by the name the signer admits it under"
            )
        return

    [conf] = [doc["data"]["nats.conf"] for doc in docs if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "rask-nats-config"]
    includes = [line.strip().removeprefix("include ").removesuffix(";") for line in conf.splitlines() if line.strip().startswith("include ")]
    assert len(includes) == 2 and '"routes"' not in conf, f"operator mode is not two included files, with the routes moved into one:\n{conf}"
    [box] = [
        json.loads(doc["stringData"]["default.json"]) for doc in docs if doc.get("kind") == "Secret" and doc["metadata"]["name"] == "rask-nats-box-contexts"
    ]
    assert box.get("creds", "").startswith(next(iter(mounts["Deployment/rask-nats-box/nats-box"]))), (
        f"nats-box's context does not use the credential it mounts: {box}"
    )
    [reloader] = [c for workload, name, c in chart_render.containers(docs) if workload == "StatefulSet/rask-nats" and name == "reloader"]
    for include in includes:
        target = posixpath.normpath(posixpath.join("/etc/nats-config", include))
        directory, file = posixpath.split(target)
        secret = mounts["StatefulSet/rask-nats/nats"].get(directory)
        assert secret and file in written[secret]["spec"]["target"]["template"]["data"], f"nats.conf includes {target}, a file no mounted ExternalSecret writes"
        assert target in reloader["args"], f"the config reloader does not watch {target}, so a rotated credential never reaches the server"


_CAT = ("--set", "services.catalog.appId=cat")


@pytest.mark.parametrize(
    ("sets", "refusal"),
    [
        pytest.param(
            _CAT, "the service cat connects to the bus as the user cat, which nats.auth.users does not declare", id="a-user-the-table-does-not-declare"
        ),
        pytest.param(
            (*_CAT, "--set-json", 'nats.auth.users.cat={"publish":["catalog.control.v1"],"subscribe":["_INBOX.>"]}'),
            "nats.auth.users.cat grants the service cat no inbox of its own (_INBOX_cat.>)",
            id="a-user-with-only-the-shared-inbox",
        ),
        pytest.param(
            ("--set", "nats.auth.users.catalog.serviceAccount=elsewhere"),
            "nats.auth.users.catalog.serviceAccount: the lakehouse's own bus user takes its ServiceAccount from the chart",
            id="a-lakehouse-row-naming-a-service-account",
        ),
        pytest.param(
            ("--set-json", 'nats.auth.users.client={"serviceAccount":"rask-sa-catalog","publish":["client.x"],"subscribe":["_INBOX_client.>"]}'),
            'nats.auth.users.client.serviceAccount: "rask-sa-catalog" is the lakehouse\'s own ServiceAccount',
            id="a-client-row-naming-a-lakehouse-service-account",
        ),
        pytest.param(
            ("--set-json", 'nats.auth.users.client={"serviceAccount":"default","publish":["client.x"],"subscribe":["_INBOX_client.>"]}'),
            "nats.auth.users.client.serviceAccount: \"default\" is the lakehouse's own ServiceAccount or the namespace's shared default",
            id="a-client-row-naming-default",
        ),
        pytest.param(("--set", "nats.auth.sessionSeconds=600"), "sessionSeconds:599", id="a-session-outliving-its-token"),
        pytest.param(("--set", "nats.auth.sessionSeconds=30"), "sessionSeconds:60", id="a-session-under-a-minute"),
    ],
)
def test_a_service_whose_bus_user_cannot_take_its_own_connection_fails_the_render(sets: tuple[str, ...], refusal: str) -> None:
    """Deployed, a user the table does not declare is admitted by no signer, and one with only the shared inbox receives no
    acknowledgement, so its publishes time out while the pod stays Ready. A client's row that bound a lakehouse
    ServiceAccount would give the lakehouse's pods the client's grants."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render(*DEFAULT_ARGS, *sets)
    # Helm words a schema refusal differently between releases (3.16.4: "Must be less than or equal to 599"; 3.22.0:
    # "maximum: got 600, want 599"), so only the value and the bound are read. Every other refusal is the chart's own text.
    value, _, bound = refusal.partition(":")
    assert (value in refused.value.stderr and bound in refused.value.stderr) if bound.isdigit() else refusal in refused.value.stderr


def _fixture_operator_mode(docs: tuple[dict, ...]) -> dict[str, object]:
    """What the NATS fixture renders for a session user to connect by."""
    by = {(doc.get("kind"), doc["metadata"]["name"]): doc for doc in docs}
    [conf] = [doc["data"]["nats.conf"] for doc in docs if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "rask-nats-config"]
    auth = by.get(("ExternalSecret", "rask-nats-auth"))
    server = auth["spec"]["target"]["template"]["data"]["server.conf"] if auth else ""
    return {
        "tls": '"cert_file": "/etc/nats-certs/nats/tls.crt"' in conf,
        "ca": ("ConfigMap", "rask-nats-ca") in by and ("Secret", "rask-nats-tls") in by,
        "sentinel": "default_sentinel" in server,
        "signer": by.get(("Deployment", "rask-nats-signer")),
        "review": [
            doc
            for doc in docs
            if doc.get("kind") == "ClusterRoleBinding"
            and doc["roleRef"]["name"] == "system:auth-delegator"
            and doc["subjects"] == [{"kind": "ServiceAccount", "name": "rask-nats-signer", "namespace": "default"}]
        ],
    }


def test_the_fixture_bus_admits_session_users_only_in_operator_mode() -> None:
    """The server hands a connection that brings no NATS credential to the stand-in signer (`default_sentinel`), which has
    the cluster review the ServiceAccount token. The token crosses the wire, so the client port serves TLS."""
    on = _fixture_operator_mode(chart_render.render_fixture("nats", "--set", "nats.auth.server=true"))
    off = _fixture_operator_mode(chart_render.render_fixture("nats"))

    assert on["tls"] and on["ca"] and on["sentinel"] and on["review"], f"operator mode lacks TLS, its CA, the sentinel or the signer's TokenReview right: {on}"
    signer = on["signer"]
    assert isinstance(signer, dict) and signer["spec"]["replicas"] == 2, "operator mode runs no replicated stand-in signer"
    pod = signer["spec"]["template"]["spec"]
    [container] = pod["containers"]
    args = container["args"]
    assert "command" not in container and pod["serviceAccountName"] == "rask-nats-signer" and pod["automountServiceAccountToken"] is True
    assert "--url=tls://rask-nats:4222" in args and "--ca=/etc/bus-signer/ca/ca.crt" in args, f"the signer does not dial the bus over TLS: {args}"
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["table"]["configMap"]["name"] == "rask-nats-permissions" and volumes["ca"]["configMap"]["name"] == "rask-nats-ca"
    context = container["securityContext"]
    assert (context["readOnlyRootFilesystem"], context["allowPrivilegeEscalation"], context["capabilities"]["drop"]) == (True, False, ["ALL"])
    assert off == {"tls": False, "ca": False, "sentinel": False, "signer": None, "review": []}, f"with operator mode off the fixture renders {off}"
