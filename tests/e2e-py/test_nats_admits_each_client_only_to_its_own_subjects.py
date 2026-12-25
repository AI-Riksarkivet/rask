"""Each client of the bus may do what it needs and nothing more, and loses no event when its session or connection ends.

What each user may do is checked against `PUBLISHERS` and against the calls the servers logged, because the chart's own
table cannot show that it grants too much.
"""

import asyncio
import base64
import json
import logging
import os
import secrets
import shutil
import subprocess
from collections import Counter
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, Final

import nats
import pytest
from nats.js.errors import APIError
from nats_auth_rig import (
    JOB_BACKOFF,
    RENDER_ARGS,
    VALUES_ENV,
    Client,
    Link,
    Permissions,
    Pki,
    Pod,
    Rig,
    Tools,
    client_calls,
    matches,
    secrets_in,
    stream_job_script,
    unused_grants,
    violations,
)
from pydantic import BaseModel, ConfigDict

from lakehouse.events import bus as seam
from lakehouse.events.bus import Bus, BusSettings, BusUnavailableError, Follow, StreamPage, bus_session, publish_event
from lakehouse.events.bus_delivery import Delivery
from lakehouse.events.cloud_events import STRUCTURED_CONTENT_TYPE, TRACE_ATTRIBUTES, CloudEvent
from lakehouse.process.supervision import Supervisor
from tests.chart.chart_render import DEFAULT_ARGS, containers, env_of, render, render_fixture


pytestmark = pytest.mark.nats_auth

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[2]
#: The test's own user for arranging and reading the bus, so that its calls are not counted as those of a chart user.
RIG = "rask-test-rig"
OWN_CONNECTION_TOPICS = ("lineage.events.v1", "catalog.control.v1")
#: The topic that announces commits, and the topic of the catalog's control events.
LINEAGE_TOPIC, CONTROL_TOPIC = OWN_CONNECTION_TOPICS
#: The stream that keeps the control topic.
CONTROL_STREAM = "CATALOG_CONTROL"
#: The stream that keeps the commit topic.
LINEAGE_STREAM = "LINEAGE"
#: How long to repeat a read while the server that answers it lacks the newest messages or still holds some past their age.
_REPLICA_CAUGHT_UP_WITHIN = 5.0
#: How long the stream keeps a message while the test has retention remove some.
_RETENTION_SECONDS = 3
#: A user of the test's own that may first listen only on the shared inbox, so the acknowledgements sent to its own inbox
#: would never reach it.
UNHEARD = "rask-test-unheard"
#: Longer than the test runs, so that a client keeps its first session to the end.
_LONG_SESSION = 3600
#: The shortest session `BusSettings` accepts. A client renews it 5 s before its end.
_SHORT_SESSION = 20
#: How many session lengths a client has to keep publishing through.
_SESSION_LENGTHS = 3
_PUBLISH_EVERY = 0.25
#: Long enough to cover both the renewal and the end of a short session.
_SIGNERS_AWAY = 14.0
#: Shorter than the service's own values, so that a cut of a few seconds outlasts nats-py's reconnects. They are not
#: settings, so the test patches them into `lakehouse.events.bus`.
_RECONNECT_ATTEMPTS = 3
_RECONNECT_WAIT_SECONDS = 1
_PAUSE_SECONDS = (0.5, 1.0)

#: Chart values under which one consumer, `maintenance-arrival`, is no longer declared.
_ARRIVAL_RETIRED = ("--set", "maintenance.arrivalEnabled=false")
#: The metadata key under which the stream Job writes its release on each consumer it declares.
_MARK = "rask.dev/release"
#: How many events the commit topic's stream holds before the stream Job first runs.
_HELD_BEFORE = 5
#: How many control events a burst carries, and the bytes of padding in each.
_BURST, _BURST_BYTES = 2000, 2048
#: Bodies and headers that any publisher may send, and that nats-py 2.17.0 takes for the server's own status messages: an
#: idle heartbeat, an empty pull and a failure.
_STATUS_HEADED: tuple[tuple[bytes, dict[str, str]], ...] = (
    (b"", {"Status": "100", "Description": "Idle Heartbeat"}),
    (b"", {"Status": "408", "Description": "Request Timeout"}),
    (b"no envelope", {"Status": "500"}),
)
#: How long nats-py may take to give up a cut connection, with room for a busy host.
_OUTAGE_WITHIN = 30.0


def _values() -> Path:
    return Path(os.environ.get(VALUES_ENV) or REPO / "chart" / "values.yaml")


#: Who may publish each data subject; every other user must be refused. Take a new entry from the code that publishes, not
#: from the chart's table, which this checks.
PUBLISHERS: Final[frozendict[str, frozenset[str]]] = frozendict(
    {
        LINEAGE_TOPIC: frozenset({"catalog"}),
        CONTROL_TOPIC: frozenset({"catalog"}),
        "dlq.lineage.events": frozenset(),
        "maintenance.task.probe": frozenset({"maintenance-worker"}),
        "maintenance.schedule.probe": frozenset({"maintenance-worker"}),
        "$KV.MAINTENANCE_CLAIMS.probe": frozenset({"maintenance-worker"}),
        "store.events": frozenset({"object-store"}),
    }
)
#: The users of the stream Job, nats-box, maintenance's worker and the development store.
OTHER_CLIENTS = frozenset({"admin", "monitor", "maintenance-worker", "object-store"})
#: The users of the lakehouse's own pods, which must connect with a token and never with a stored key.
SESSION_USERS = frozenset({"admin", "catalog", "maintenance-worker"})
#: The users whose every grant this test uses. `maintenance-worker` is left out, since its queue does not run here.
DRIVEN = frozenset({"admin", "monitor", "catalog", "object-store"})
#: Requests that the servers must refuse to a user: here, any consumer the catalog tries to create.
REFUSED_CALLS: Final[frozendict[str, tuple[str, ...]]] = frozendict(
    {
        "catalog": (
            f"$JS.API.CONSUMER.CREATE.{CONTROL_STREAM}",
            f"$JS.API.CONSUMER.CREATE.{CONTROL_STREAM}.lane-own.{CONTROL_TOPIC}",
            f"$JS.API.CONSUMER.DURABLE.CREATE.{CONTROL_STREAM}.lane-own",
            "$JS.API.CONSUMER.CREATE.LINEAGE",
            "$JS.API.CONSUMER.CREATE.DLQ",
        ),
    }
)
#: JetStream's answer to a publish on a subject already holding the one message its stream keeps.
_ONE_PER_SUBJECT = 10077


def _is_data_subject(subject: str) -> bool:
    """Whether `subject` carries an application's data. `$SYS.REQ.USER.INFO` is how a client asks who it is."""
    return not subject.startswith(("$JS.", "_INBOX")) and subject != "$SYS.REQ.USER.INFO"


def _lane_runs_the_charts_images(tools: Tools, docs: tuple[dict, ...]) -> list[str]:
    """A finding for each binary under test that comes from another image than the chart or the NATS fixture deploys.

    A binary built for the test names its dockerfile, which must be that of an image the fixture runs.
    """
    deployed = {c["image"] for _, _, c in containers((*docs, *render_fixture("nats")))}
    signing = {c["image"].rpartition("/")[2].partition(":")[0] for _, _, c in containers(render_fixture("nats", "--set", "nats.auth.server=true"))}
    findings = []
    for tool, source in sorted(tools.images.items()):
        if source.endswith(".dockerfile"):
            if not (REPO / source).is_file() or Path(source).stem not in signing:
                findings.append(f"the lane builds {tool} from {source}, of which the NATS fixture runs no image")
        elif source not in deployed:
            findings.append(f"the lane runs {tool} from {source}, which neither the chart nor a fixture deploys")
    return findings + [
        f"the lane names no source for {tool}" for tool in sorted({"nsc", "nats-server", "bus-signer", "job/nats", "box/nats"} - tools.images.keys())
    ]


def _table_names_every_client(table: dict[str, Permissions], services: list[str], sessions: set[str]) -> list[str]:
    """The chart's users are the services and `OTHER_CLIENTS`, and the session users among them are `SESSION_USERS`."""
    clients = OTHER_CLIENTS | set(services)
    findings = [f"no table user for {user}, which the render needs a credential for" for user in sorted(clients - set(table))]
    findings += [f"the table issues {user}, which no client connects as" for user in sorted(set(table) - clients)]
    return findings + ([f"the session users are {sorted(sessions)}, not {sorted(SESSION_USERS)}"] if sessions != SESSION_USERS else [])


def _data_grants_beyond_the_publishers(table: dict[str, Permissions]) -> list[str]:
    """A finding for each data subject a user may publish without a matching entry in `PUBLISHERS`."""
    return [
        f"{user} may publish {grant}, which covers no data subject PUBLISHERS gives it"
        for user, permissions in sorted(table.items())
        for grant in permissions.publish
        if _is_data_subject(grant) and not any(user in owners and matches(grant, subject) for subject, owners in PUBLISHERS.items())
    ]


def _services(docs: tuple[dict, ...]) -> list[str]:
    """The bus users that the rendered chart's containers publish events as. `OTHER_CLIENTS` publish none."""
    return sorted({env["RASK_BUS_USER"] for _, _, container in containers(docs) if "RASK_BUS_USER" in (env := env_of(container))} - OTHER_CLIENTS)


def _lane_event(**data: str) -> CloudEvent:
    """An event with an id of its own."""
    return CloudEvent(id=f"lane-{secrets.token_hex(12)}", source="rask/lane", type="rask.test.lane.v1", data=data)


async def _until(holds: Callable[[], bool], within: float) -> bool:
    """Whether `holds` came true within `within` seconds."""
    deadline = asyncio.get_running_loop().time() + within
    while not holds():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.1)
    return True


async def _up(session: Bus) -> bool:
    """Whether the service's connection reports itself as ready."""
    try:
        await session.answering()
    except ConnectionError:
        return False
    return True


async def _settles(session: Bus, *, up: bool, within: float) -> bool:
    """Whether the connection came up, or went down with `up=False`, within `within` seconds."""
    deadline = asyncio.get_running_loop().time() + within
    while await _up(session) is not up:
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.1)
    return True


@asynccontextmanager
async def _session_of(settings: BusSettings) -> AsyncGenerator[Bus]:
    """The connection a service opens with `settings`, whether or not it comes up."""
    async with Supervisor() as loops, bus_session(loops, settings) as session:
        assert session is not None, "the seam opens no connection for a process named a bus"
        yield session


@asynccontextmanager
async def _connected_as(rig: Rig, user: str, url: str | None = None, *, session_seconds: int = _LONG_SESSION, pod: Pod | None = None) -> AsyncGenerator[Bus]:
    """The connection a service of `user` opens from its pod, once it is up."""
    settings = (pod or rig.pod(user)).settings(url or rig.url, session_seconds)
    async with _session_of(settings) as session:
        assert await _settles(session, up=True, within=20), f"the seam never connected to the bus as {user}, having met {sorted(session._said)}"
        yield session


def _headers(message: dict[str, Any]) -> dict[str, str]:
    """A stored message's headers, which the API returns as one base64 block whose first line is a version."""
    lines = base64.b64decode(message.get("hdrs", "")).decode().split("\r\n")[1:]
    return {name.strip(): value.strip() for name, _, value in (line.partition(":") for line in lines if line)}


async def _stream_of(rig: Client, topic: str) -> str:
    """The one stream that captures `topic`."""
    (stream,) = (await rig.request("$JS.API.STREAM.NAMES", {"subject": topic}) or {}).get("streams") or [""]
    return stream


async def _kept_under(rig: Client, stream: str, since: int, message_id: str) -> list[dict[str, Any]]:
    """The messages with id `message_id` that `stream` took after sequence `since`."""
    last = (await _last_seqs(rig)).get(stream, since)
    kept = []
    for seq in range(since + 1, last + 1):
        message = ((await rig.request(f"$JS.API.STREAM.MSG.GET.{stream}", {"seq": seq})) or {}).get("message") or {}
        if _headers(message).get("Nats-Msg-Id") == message_id:
            kept.append(message)
    return kept


async def _published_once_under_its_id(session: Bus, user: str, topic: str, rig: Client) -> list[str]:
    """An event published twice, as happens when its first publish is retried, succeeds both times and is stored once."""
    stream = await _stream_of(rig, topic)
    since = (await _last_seqs(rig)).get(stream, -1)
    event = _lane_event(probe=user)
    try:
        await publish_event(session, event, topic=topic, timeout_seconds=5)
        await publish_event(session, event, topic=topic, timeout_seconds=5)
    except (BusUnavailableError, TimeoutError) as exc:
        return [f"{user} publishes {topic} on its own connection, and the bus did not take it: {type(exc).__name__}: {exc}"]
    kept = await _kept_under(rig, stream, since, event.id)
    if len(kept) != 1:
        return [f"{stream} keeps {len(kept)} messages under the id of the one event {user} published twice on {topic}"]
    stored = json.loads(base64.b64decode(kept[0]["data"]))
    # Each publish adds its own trace to the stored event.
    carried = (_headers(kept[0]).get("Content-Type"), {name: value for name, value in stored.items() if name not in TRACE_ATTRIBUTES})
    return [] if carried == (STRUCTURED_CONTENT_TYPE, event.as_wire()) else [f"{stream} keeps {user}'s event on {topic} as {carried}"]


async def _an_id_another_message_holds_is_not_delivered(session: Bus, user: str, topic: str, squatter: Client) -> list[str]:
    """An event whose id another publisher already used must fail to publish.

    The stream drops it as a duplicate but still acknowledges it, so without a check the event would be lost.
    """
    event = _lane_event(probe=user)
    other = {"specversion": "1.0", "id": event.id, "source": "rask/lane", "type": "rask.test.lane.v1", "data": {"probe": "another publisher"}}
    await squatter.publish(topic, json.dumps(other).encode(), timeout=5, headers={"Nats-Msg-Id": event.id})
    try:
        await publish_event(session, event, topic=topic, timeout_seconds=5)
    except BusUnavailableError:
        return []
    return [f"{user}'s event on {topic} was taken as delivered while the stream holds another message under its id"]


async def _services_publish_as_themselves(bus: Rig, services: list[str], rig: Client, probes: dict[str, Client]) -> list[str]:
    """Each service publishes to each of its topics, once with a new event id and once with an id already taken."""
    findings: list[str] = []
    for user in services:
        async with _connected_as(bus, user) as session:
            for topic in (topic for topic in OWN_CONNECTION_TOPICS if user in PUBLISHERS[topic]):
                findings += await _published_once_under_its_id(session, user, topic, rig)
                squatter = probes[min(PUBLISHERS[topic] - {user}, default=user)]
                findings += await _an_id_another_message_holds_is_not_delivered(session, user, topic, squatter)
    return findings


def _ended(caplog: pytest.LogCaptureFixture, user: str) -> int:
    """How many of `user`'s connections were logged as closed for good, after which the service opens another."""
    return sum(1 for r in caplog.records if r.name == seam.__name__ and r.getMessage() == "bus_connection_ended" and r.__dict__.get("user") == user)


def _faults(caplog: pytest.LogCaptureFixture, user: str, since: int) -> str:
    """What `user`'s connections logged as going wrong, from the record numbered `since` on."""
    told = [
        f"{r.getMessage()} {r.__dict__['error']}"
        for r in caplog.records[since:]
        if r.name == seam.__name__ and r.getMessage() in {"bus_error", "bus_not_connected"} and r.__dict__.get("user") == user
    ]
    return f"it logged {told}"


async def _a_service_outlasts_a_bus_it_cannot_reach(bus: Rig, user: str, rig: Client, caplog: pytest.LogCaptureFixture) -> list[str]:
    """A service cut off from the bus fails its publishes at once, and publishes again without a restart.

    After a short cut nats-py reconnects the same client. After a long one it gives up, and the service opens a new client.
    """
    findings: list[str] = []
    topic, clock = LINEAGE_TOPIC, asyncio.get_running_loop().time
    link = Link(bus.broker.port, bus.pki)
    await link.start()
    try:
        async with _connected_as(bus, user, link.url) as session:
            ended_once, first, cut_at = _ended(caplog, user), session._client, len(caplog.records)
            await link.stop()
            if not await _settles(session, up=False, within=10):
                findings.append(f"{user}'s connection still answers as up 10 s after its bus was cut off")
            asked = clock()
            try:
                await publish_event(session, _lane_event(probe=user), topic=topic, timeout_seconds=30)
            except BusUnavailableError:
                if (waited := clock() - asked) > 1:
                    findings.append(f"a publish with no connection to the bus took {waited:.1f} s to fail")
            except TimeoutError:
                findings.append("a publish with no connection to the bus waited out its timeout")
            else:
                findings.append("a publish with no connection to the bus was taken as delivered")
            await link.start()
            if not await _settles(session, up=True, within=15) or session._client is not first or _ended(caplog, user) != ended_once:
                findings.append(
                    f"nats-py did not reconnect {user} by itself after a short cut ({_ended(caplog, user) - ended_once} connections ended):"
                    f" {_faults(caplog, user, cut_at)}"
                )
            findings += await _published_once_under_its_id(session, user, topic, rig)

            cut_at = len(caplog.records)
            await link.stop()
            if not await _until(lambda: _ended(caplog, user) > ended_once, 30):
                findings.append(f"the seam never opened another client for {user} once nats-py had given its connection up: {_faults(caplog, user, cut_at)}")
            await link.start()
            if not await _settles(session, up=True, within=20):
                findings.append(f"the seam did not connect {user} again once its bus was back: {_faults(caplog, user, cut_at)}")
            else:
                findings += await _published_once_under_its_id(session, user, topic, rig)
    finally:
        await link.stop()
    return findings


async def _a_session_with_no_inbox_of_its_own_is_not_held(bus: Rig, rig: Client, caplog: pytest.LogCaptureFixture) -> tuple[list[str], set[tuple[str, str]]]:
    """A service that may not listen on its own inbox must not count as connected, since no acknowledgement can reach it.

    Its publishes fail at once, and work after the user is granted the inbox.

    Returns:
        The findings, and the subscription the servers must have refused.
    """
    findings: list[str] = []
    topic, clock = LINEAGE_TOPIC, asyncio.get_running_loop().time
    granted = len([d for d in bus.signers.decisions() if (d.event, d.user) == ("bus_session_granted", UNHEARD)])
    async with _session_of(bus.pod(UNHEARD).settings(bus.url, _LONG_SESSION)) as session:
        if not await _until(lambda: len([d for d in bus.signers.decisions() if (d.event, d.user) == ("bus_session_granted", UNHEARD)]) >= granted + 2, 20):
            findings.append("the seam did not ask for a session again after one whose key grants it no inbox of its own")
        if await _up(session):
            findings.append("the seam answers as connected on a session that would bring it no acknowledgement")
        asked = clock()
        try:
            await publish_event(session, _lane_event(probe=UNHEARD), topic=topic, timeout_seconds=30)
        except BusUnavailableError:
            if (waited := clock() - asked) > 1:
                findings.append(f"a publish on a session with no inbox of its own took {waited:.1f} s to fail")
        except TimeoutError:
            findings.append("a publish on a session with no inbox of its own waited out its timeout")
        else:
            findings.append("a publish on a session with no inbox of its own was taken as delivered")
        own = bus.permissions(UNHEARD).model_copy(update={"subscribe": (f"_INBOX_{UNHEARD}.>",)})
        scoped_at = len(caplog.records)
        findings += [f"the servers did not take {UNHEARD}'s key scoped to its own inbox: {unheard}" for unheard in await bus.scope(UNHEARD, own)]
        if not await _settles(session, up=True, within=30):
            findings.append(f"the seam did not connect once the key's scope granted its inbox: {_faults(caplog, UNHEARD, scoped_at)}")
        else:
            findings += await _published_once_under_its_id(session, UNHEARD, topic, rig)
    return findings, {(UNHEARD, f"_INBOX_{UNHEARD}.>")}


# --- the stream Job ----------------------------------------------------------------------------------------------------


def _stream_job(bus: Rig, script: str, home: Path) -> tuple[list[str], str]:
    """Run one script of the chart's stream Job until it succeeds. Returns the findings and what the runs printed."""
    try:
        runs = bus.run_stream_job_until_done(script, home, 300.0)
    except subprocess.TimeoutExpired as exc:
        return [
            f"the stream Job did not finish as admin (its readiness loop retries a refused connection): {str(exc.stdout or '')[-600:]}\n{bus.broker.log_ends()}"
        ], ""
    printed = "".join(done.stdout + done.stderr for done in runs)
    done = runs[-1]
    if done.returncode == 0:
        return [], printed
    return [
        f"the stream Job exited {done.returncode} as admin on each of {len(runs)} runs: {(done.stdout + done.stderr)[-800:]}\n{bus.broker.log_ends()}"
    ], printed


class _Object(BaseModel):
    """One stream or consumer on the bus. A new `created` shows that it was deleted and made again."""

    model_config = ConfigDict(frozen=True)

    config: dict[str, Any]
    created: str


async def _bus_objects(rig: Client) -> dict[str, _Object]:
    """Every stream and consumer on the bus, by its name or by `<stream>/<consumer>`."""
    held: dict[str, _Object] = {}
    for stream in (await rig.request("$JS.API.STREAM.NAMES") or {}).get("streams") or []:
        info = await rig.request(f"$JS.API.STREAM.INFO.{stream}") or {}
        held[stream] = _Object(config=info.get("config") or {}, created=str(info.get("created")))
        for consumer in (await rig.request(f"$JS.API.CONSUMER.NAMES.{stream}") or {}).get("consumers") or []:
            got = await rig.request(f"$JS.API.CONSUMER.INFO.{stream}.{consumer}") or {}
            held[f"{stream}/{consumer}"] = _Object(config=got.get("config") or {}, created=str(got.get("created")))
    return held


def _declared(docs: tuple[dict, ...]) -> set[str]:
    """The streams and consumers the rendered chart declares, named as in `_bus_objects`."""
    script = stream_job_script(docs, "nats://unused:4222")
    streams = {line.split()[1] for line in script.splitlines() if line.strip().startswith(("converge_stream ", "converge_bucket "))}
    return streams | {"/".join(line.split()[1:3]) for line in script.splitlines() if line.strip().startswith("converge_consumer ")}


def _prepared(home: Path, name: str, config: dict[str, Any]) -> str:
    path = home / "laid-out" / f"{name.replace('/', '-')}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(config))
    return str(path)


async def _a_bus_holding_events_and_other_subscribers(bus: Rig, home: Path, rig: Client) -> list[str]:
    """Give the bus streams, events and other subscribers' consumers before the stream Job first runs.

    Of the two consumers, `lane-stranger` names no release and `lane-other-release` names another one.
    """
    limits = {"retention": "limits", "max_consumers": -1, "max_msgs": -1, "max_bytes": -1, "max_msgs_per_subject": -1, "max_msg_size": -1}
    stored = {**limits, "storage": "file", "discard": "old", "num_replicas": 3, "duplicate_window": 120_000_000_000}
    streams = {
        "LINEAGE": {**stored, "name": "LINEAGE", "subjects": ["lineage.events.>"]},
        "DLQ": {**stored, "name": "DLQ", "subjects": ["dlq.>"]},
        CONTROL_STREAM: {**stored, "name": CONTROL_STREAM, "subjects": ["catalog.control.>"]},
    }
    pulled = {"ack_policy": "explicit", "replay_policy": "instant", "deliver_policy": "all", "filter_subject": LINEAGE_TOPIC}
    consumers = {
        "LINEAGE/lane-stranger": {**pulled, "durable_name": "lane-stranger"},
        "LINEAGE/lane-other-release": {**pulled, "durable_name": "lane-other-release", "metadata": {_MARK: "another"}},
    }
    findings: list[str] = []

    async def laid_out(name: str, args: list[str], info: str) -> list[str]:
        """Add one stream or consumer with the nats CLI, trying again as the Job would.

        On a busy host the CLI can give up on an add that the bus then finishes, so finding the object there also counts.
        """
        printed = ""
        for wait in (0.0, *JOB_BACKOFF):
            await asyncio.sleep(wait)
            done = await asyncio.to_thread(bus.run_cli, args, RIG, home)
            if done.returncode == 0 or "config" in (await rig.request(info) or {}):
                return []
            printed = done.stdout + done.stderr
        return [f"{name} could not be laid out: {printed[-400:]}\n{bus.broker.log_ends()}"]

    for name, config in streams.items():
        findings += await laid_out(name, ["stream", "add", name, "--config", _prepared(home, name, config)], f"$JS.API.STREAM.INFO.{name}")
    for name, config in consumers.items():
        stream, consumer = name.split("/")
        args = ["consumer", "add", stream, consumer, "--config", _prepared(home, name, config)]
        findings += await laid_out(name, args, f"$JS.API.CONSUMER.INFO.{stream}.{consumer}")
    if findings:
        return findings
    catalog = await bus.client("catalog", answer_within=10.0)
    try:
        for n in range(_HELD_BEFORE):
            await catalog.publish(LINEAGE_TOPIC, json.dumps(_lane_event(held=str(n)).as_wire()).encode(), timeout=10)
    finally:
        await catalog.close()
    return findings


def _id_of(delivery: Delivery) -> str:
    """The id of the event in `delivery`, or an empty string when it holds none."""
    event_id = (delivery.envelope() or {}).get("id")
    return event_id if isinstance(event_id, str) else ""


def _the_first_run_made_what_the_bus_lacked(printed: str, declared: set[str]) -> list[str]:
    """The first declaring run reports that it created what was missing and converged the three streams already there."""
    held = {"LINEAGE", "DLQ", CONTROL_STREAM}
    created = {line.split()[1].removesuffix(":") for line in printed.splitlines() if line.startswith(("stream ", "consumer ")) and line.endswith(": created")}
    converged = {
        line.split()[1].removesuffix(":")
        for line in printed.splitlines()
        if line.startswith(("stream ", "consumer ")) and line.endswith(": converged to the declared config")
    }
    if (created, converged) != (declared - held, held & declared):
        return [
            f"the declare phase's first run created {sorted(created)} and converged {sorted(converged)}, not {sorted(declared - held)} and {sorted(held & declared)}"
        ]
    return []


async def _a_second_declare_changes_nothing(bus: Rig, docs: tuple[dict, ...], home: Path, rig: Client) -> list[str]:
    """Declaring the same streams and consumers again neither changes nor remakes any of them."""
    before = await _bus_objects(rig)
    findings, _ = await asyncio.to_thread(_stream_job, bus, stream_job_script(docs, bus.url), home)
    after = await _bus_objects(rig)
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    return [f"the declare phase, second run: {finding}" for finding in findings] + (
        [f"the declare phase's second run changed {changed}: {[(before.get(n), after.get(n)) for n in changed][:2]}"] if changed else []
    )


async def _the_retire_phase_removes_nothing_it_could_not_read(bus: Rig, retired: tuple[dict, ...], home: Path, rig: Client) -> tuple[list[str], set[str]]:
    """A retiring run that cannot read the consumers fails and deletes none, since it cannot tell whose they are.

    For this run `admin` may list and delete consumers but not read one, which fails as it does while a stream's leader moves.

    Returns:
        The findings, and the servers' log lines of the run, in which refused consumer reads are expected.
    """
    granted = bus.permissions("admin")
    blind = granted.model_copy(update={"publish": tuple(s for s in granted.publish if not s.startswith("$JS.API.CONSUMER.INFO."))})
    before, logged = await _bus_objects(rig), set(bus.broker.log_text().splitlines())
    findings = [f"the servers did not take admin's key scoped without its consumer reads: {unheard}" for unheard in await bus.scope("admin", blind)]
    try:
        done = await asyncio.to_thread(bus.run_stream_job, stream_job_script(retired, bus.url, retire=True), home, 300.0)
    except subprocess.TimeoutExpired as exc:
        findings.append(f"the retire phase that can read no consumer did not finish: {str(exc.stdout or '')[-600:]}")
    else:
        if done.returncode == 0:
            findings.append(f"the retire phase exited 0 though it could read no consumer: {(done.stdout + done.stderr)[-600:]}")
    finally:
        findings += [f"the servers did not take admin's key scoped back to its row: {unheard}" for unheard in await bus.scope("admin", granted)]
    gone = sorted(before.keys() - (await _bus_objects(rig)).keys())
    return findings + ([f"the retire phase removed {gone}, though it could read no consumer"] if gone else []), set(bus.broker.log_text().splitlines()) - logged


async def _the_retire_phase_removes_what_git_declares_no_longer(bus: Rig, retired: tuple[dict, ...], home: Path, rig: Client) -> list[str]:
    """A retiring run deletes the one consumer of this release that the chart no longer declares, and nothing else."""
    before = await _bus_objects(rig)
    findings, _ = await asyncio.to_thread(_stream_job, bus, stream_job_script(retired, bus.url, retire=True), home)
    after = await _bus_objects(rig)
    removed = {"LINEAGE/maintenance-arrival"}
    if sorted(before.keys() - after.keys()) != sorted(removed):
        findings.append(f"the retire phase removed {sorted(before.keys() - after.keys())}, not {sorted(removed)}")
    kept = {"LINEAGE/lane-stranger", "LINEAGE/lane-other-release", *(_declared(retired))}
    if missing := sorted(kept - after.keys()):
        findings.append(f"the retire phase left no {missing}")
    return findings


# --- the permission table ----------------------------------------------------------------------------------------------


async def _last_seqs(rig: Client) -> dict[str, int]:
    names = await rig.request("$JS.API.STREAM.NAMES") or {}
    infos = {name: await rig.request(f"$JS.API.STREAM.INFO.{name}") or {} for name in names.get("streams") or []}
    return {name: int(info.get("state", {}).get("last_seq", -1)) for name, info in infos.items()}


async def _without_credential(bus: Rig) -> list[str]:
    """A client that presents nothing is refused when it connects, and the signer names the missing token as the reason."""
    try:
        nc = await nats.connect(bus.url, name="no-credential", tls=bus.pki.trust(), allow_reconnect=False, max_reconnect_attempts=0, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 — which exception carries the refusal is the client's choice; the text is the server's
        if "authorization violation" not in repr(exc).lower():
            return [f"a client with no credential failed to connect, but not on authorization: {exc!r}"]
        said = [d.reason for d in bus.signers.decisions() if d.event == "bus_session_refused" and d.user == "no-credential"]
        return [] if said == ["no token presented"] else [f"the signer refused the client with no credential with {said}, not once for presenting no token"]
    landed = []
    for subject in PUBLISHERS:
        try:
            ack = await nc.jetstream().publish(subject, b"{}", timeout=2)
        except Exception:  # noqa: BLE001, S112 — a refusal of this one publish is the outcome being looked for
            continue
        landed.append(f"a client with no credential published {subject} (stream {ack.stream} seq {ack.seq})")
    await nc.close()
    return landed or ["a client with no credential connected"]


async def _refused_a_session(bus: Rig, settings: BusSettings, reason: str) -> list[str]:
    """A service with `settings` is refused by the signer for `reason` and does not connect."""
    refused = len([d for d in bus.signers.decisions() if d.reason == reason])
    async with _session_of(settings) as session:
        if not await _until(lambda: len([d for d in bus.signers.decisions() if d.reason == reason]) > refused, 20):
            return [f"the signer never refused {settings.user} a session for {reason!r}: {bus.signers.decisions()[-3:]}"]
        return [f"the seam connected as {settings.user} though the signer refused it for {reason!r}"] if await _up(session) else []


async def _a_pod_presents_only_its_token(bus: Rig) -> list[str]:
    """A pod sends its token only to a bus it can verify, and is refused without a valid token for the user it asks to be."""
    findings: list[str] = []
    stranger = Pki.make(bus.home / "stranger-pki")
    pod = bus.pod("catalog")
    shutil.copyfile(stranger.ca, pod.ca_file)
    reviewed = bus.reviewer.reviewed(bus.table.users["catalog"].service_account)
    async with _session_of(pod.settings(bus.url, _LONG_SESSION)) as session:
        if await _settles(session, up=True, within=8):
            findings.append("the seam connected to a bus whose certificate does not chain to the CA its pod was given")
    if bus.reviewer.reviewed(bus.table.users["catalog"].service_account) != reviewed:
        findings.append("a pod that could not verify the bus's certificate had its token reviewed: it was sent before the bus was verified")
    admin = bus.table.users["admin"]
    findings += await _refused_a_session(
        bus,
        bus.pod("admin", account=bus.table.users["catalog"].service_account).settings(bus.url, _LONG_SESSION),
        "service account is not that bus user's",
    )
    forged = bus.pod("admin", account=admin.service_account)
    forged.token_file.write_text(f"forged-{secrets.token_urlsafe(16)}")
    findings += await _refused_a_session(bus, forged.settings(bus.url, _LONG_SESSION), "token review: not authenticated")
    return findings + await _without_credential(bus)


async def _owner_publish(client: Client, user: str, subject: str) -> list[str]:
    """Publish to a subject that `user` may publish. Returns a finding if it is refused."""
    try:
        await client.publish(subject, json.dumps({"probe": user}).encode(), timeout=3)
    except APIError as exc:
        # An answer from the stream shows that the publish was allowed. A task subject keeps one message, which an earlier
        # probe already put there.
        return [] if exc.err_code == _ONE_PER_SUBJECT else [f"{user} publishes {subject} and its stream refused it: {exc}"]
    except Exception as exc:  # noqa: BLE001 — any failure to land is the finding
        return [f"{user} publishes {subject} and was refused ({type(exc).__name__})"]
    return []


async def _permitted_inside_the_window(clients: dict[str, Client]) -> list[str]:
    """Have an owner publish to every owned subject while others' publishes are being refused.

    The streams then hold new messages that are allowed, which `_landed_in_the_window` must tell from the forbidden ones.
    """
    findings: list[str] = []
    for subject, owners in sorted(PUBLISHERS.items()):
        if (owner := next((user for user in sorted(owners) if user in clients), None)) is not None:
            findings += await _owner_publish(clients[owner], owner, subject)
    return findings


async def _publish_matrix(
    bus: Rig, table: dict[str, Permissions], rig: Client
) -> tuple[list[str], set[tuple[str, str]], set[tuple[str, str]], dict[str, Client]]:
    """Every user publishes to every data subject and tries to listen on every other user's inbox.

    Returns:
        The findings, the publishes and the subscriptions that the servers must have refused, and the clients by user.
    """
    clients = {user: await bus.client(user, name=f"probe-{user}") for user in table}
    findings: list[str] = []
    # The development store reads this before it publishes, so the grant must be there and used.
    if await clients["object-store"].request("$JS.API.STREAM.INFO.STORE_EVENTS") is None:
        findings.append("the store's read of STORE_EVENTS's info was not answered")
    for user, client in clients.items():
        for subject in (s for s in PUBLISHERS if user in PUBLISHERS[s]):
            findings += await _owner_publish(client, user, subject)
    foreign = {(user, s) for user in clients for s in PUBLISHERS if user not in PUBLISHERS[s]}
    marker = secrets.token_hex(16)
    before = await _last_seqs(rig)
    findings += await _permitted_inside_the_window(clients)
    for user, subject in sorted(foreign):
        await clients[user].nc.publish(subject, json.dumps({"probe": user, "refused": marker}).encode())
    overheard = {(user, f"{table[owner].inbox}.>") for owner in table if table[owner].inbox != "_INBOX" for user in table if user != owner}
    for user, inbox in sorted(overheard):
        await clients[user].nc.subscribe(inbox)
    for client in clients.values():
        await client.settle()
    findings += await _landed_in_the_window(rig, before, await _last_seqs(rig), marker)
    return findings, foreign, overheard, clients


async def _landed_in_the_window(rig: Client, before: dict[str, int], after: dict[str, int], marker: str) -> list[str]:
    """A finding for each message between `before` and `after` that carries `marker`, or that cannot be read."""
    findings: list[str] = []
    for name in sorted(before.keys() | after.keys()):
        first, last = before.get(name, 0), after.get(name, -1)
        if first < 0 or last < first:
            findings.append(f"stream {name} cannot be read across the refused-publish window (last_seq {first} -> {last})")
            continue
        for seq in range(first + 1, last + 1):
            got = await rig.request(f"$JS.API.STREAM.MSG.GET.{name}", {"seq": seq})
            message = (got or {}).get("message")
            if message is None:
                findings.append(f"stream {name} took seq {seq} inside the refused-publish window, and the rig cannot read it: {got}")
            elif marker.encode() in base64.b64decode(message.get("data", "")):
                findings.append(f"stream {name} took a publish that must be refused, at seq {seq} on {message.get('subject')}")
    return findings


async def _calls_outside_a_row_are_refused(probes: dict[str, Client]) -> tuple[list[str], set[tuple[str, str]]]:
    """Send each of `REFUSED_CALLS`. Returns the findings and the calls the servers must have refused."""
    findings: list[str] = []
    refused: set[tuple[str, str]] = set()
    for user, subjects in REFUSED_CALLS.items():
        for subject in subjects:
            if (answer := await probes[user].request(subject)) is not None:
                findings.append(f"{user} sent {subject}, outside its row, and the bus answered {answer}")
            refused.add((user, subject))
    return findings, refused


# --- the catalog's control lane ----------------------------------------------------------------------------------------


class _Followed:
    """The events that each catalog replica was given, in order."""

    def __init__(self) -> None:
        self.handed: dict[str, list[tuple[int, str]]] = {}
        #: What handling an event raises, by the event's `leg` and `n`. The event is recorded first.
        self.failing: dict[tuple[str, str], type[BaseException]] = {}

    def handle_of(self, replica: str) -> Follow:
        handed = self.handed.setdefault(replica, [])

        async def handle(delivery: Delivery) -> None:
            handed.append((delivery.sequence, _id_of(delivery)))
            data = (delivery.envelope() or {}).get("data")
            failure = self.failing.get((data.get("leg"), data.get("n"))) if isinstance(data, dict) else None
            if failure is not None:
                raise failure("this replica's handling of the event failed")

        return handle

    def ids(self, replica: str) -> list[str]:
        return [event_id for _, event_id in self.handed.get(replica, [])]


async def _control_consumers(rig: Client) -> set[str]:
    return set((await rig.request(f"$JS.API.CONSUMER.NAMES.{CONTROL_STREAM}") or {}).get("consumers") or [])


async def _followers(stack: AsyncExitStack, bus: Rig, followed: _Followed, replicas: tuple[str, ...], publisher: Bus) -> dict[str, asyncio.Task[None]]:
    """Have `replicas` follow the control topic, and return once all of them do.

    A follower gets only events published after it began, so this publishes events until every replica gets the latest.
    """
    following = {}
    for replica in replicas:
        session = await stack.enter_async_context(_connected_as(bus, "catalog"))
        following[replica] = asyncio.create_task(session.follow(CONTROL_STREAM, CONTROL_TOPIC, followed.handle_of(replica)), name=f"follow-{replica}")
    for n in range(30):
        (latest,) = await _publish_control(publisher, 1, f"begun-{n}")
        if await _until(lambda latest=latest: all(followed.ids(replica)[-1:] == [latest] for replica in replicas), 2):
            break
    return following


async def _publish_control(publisher: Bus, count: int, leg: str) -> list[str]:
    ids = []
    for n in range(count):
        event = _lane_event(leg=leg, n=str(n))
        await publish_event(publisher, event, topic=CONTROL_TOPIC, timeout_seconds=10)
        ids.append(event.id)
    return ids


async def _the_catalogs_control_lane(bus: Rig, publisher: Bus, rig: Client, caplog: pytest.LogCaptureFixture) -> list[str]:
    """Two catalog replicas each get every control event published after they began, once and in order.

    That holds when handling an event fails, when a message looks like a status of the server, in a burst, and after the
    stream is made again. Replicas that read the stream by sequence see the same messages.
    """
    findings: list[str] = []
    followed = _Followed()
    held = await _publish_control(publisher, 2, "held-before")
    async with AsyncExitStack() as stack:
        following = await _followers(stack, bus, followed, ("one", "two"), publisher)
        began = {replica: len(followed.ids(replica)) for replica in following}
        if any(set(held) & set(followed.ids(replica)) for replica in following) or not all(began.values()):
            return [f"control lane: the followers began with {followed.handed}, having begun after {held}"]

        def since(replica: str) -> list[str]:
            return followed.ids(replica)[began[replica] :]

        # A handler raises `CancelledError` when something it awaits is cancelled. That must not stop the follower.
        followed.failing.update({("followed", "1"): RuntimeError, ("followed", "3"): asyncio.CancelledError})
        first = await _publish_control(publisher, 5, "followed")
        for replica in following:
            if not await _until(lambda r=replica: len(since(r)) >= len(first), 30) or since(replica) != first:
                findings.append(f"control lane, two followers: {replica} was handed {since(replica)}, not {first}")
        unhandled = [r for r in caplog.records if r.name == seam.__name__ and r.getMessage() == "bus_followed_message_not_handled"]
        if len(unhandled) != len(followed.failing) * len(following):
            findings.append(
                f"control lane, a handling that fails: it was said {len(unhandled)} times, not {len(followed.failing)} times by each of the {len(following)} followers"
            )
        raw = await bus.client("catalog", answer_within=10.0)
        try:
            for body, headers in _STATUS_HEADED:
                await raw.publish(CONTROL_TOPIC, body, timeout=10, headers=headers)
            second = await _publish_control(publisher, 5, "behind-a-status-header")
            wanted = first + [""] * len(_STATUS_HEADED) + second
            for replica in following:
                if not await _until(lambda r=replica: len(since(r)) >= len(wanted), 30) or since(replica) != wanted:
                    findings.append(
                        f"control lane, a status header: {replica} was handed {since(replica)[len(first) :]} after it, not each headed message and {second}"
                    )
            # Plain publishes wait for no acknowledgement, so they arrive as fast as one connection can send.
            padding = "x" * _BURST_BYTES
            for n in range(_BURST):
                await raw.nc.publish(CONTROL_TOPIC, json.dumps({"id": f"burst-{n}", "padding": padding}).encode())
            await raw.settle()
        finally:
            await raw.close()
        burst = [f"burst-{n}" for n in range(_BURST)]
        for replica in following:
            if not await _until(lambda r=replica: len(since(r)) >= len(wanted) + _BURST, 120):
                findings.append(f"control lane, burst: {replica} was handed {len(since(replica)) - len(wanted)} of {_BURST}")
            elif since(replica)[len(wanted) :] != burst:
                findings.append(f"control lane, burst: {replica} was not handed the burst whole and in order")
        if consumers := await _control_consumers(rig):
            findings.append(f"control lane: the followers left {sorted(consumers)} on {CONTROL_STREAM}, where a follower holds no consumer")
        # A place that one replica gave a reader must work at the other.
        readers = [await stack.enter_async_context(_connected_as(bus, "catalog")) for _ in range(2)]
        recent = await _read_once_held(
            readers[0], CONTROL_STREAM, CONTROL_TOPIC, lambda page: [_id_of(m) for m in page.messages] == burst[-5:], after=0, limit=5
        )
        onward = (
            await _read_once_held(
                readers[1],
                CONTROL_STREAM,
                CONTROL_TOPIC,
                lambda page: [_id_of(m) for m in page.messages] == burst[-3:],
                after=recent.messages[1].sequence,
                limit=5,
            )
            if len(recent.messages) > 1
            else None
        )
        if [_id_of(m) for m in recent.messages] != burst[-5:] or recent.gap or recent.end != recent.messages[-1].sequence:
            findings.append(f"control lane, a read: a new reader was answered {[_id_of(m) for m in recent.messages]} (gap {recent.gap}), not the last five")
        elif onward is None or [_id_of(m) for m in onward.messages] != burst[-3:] or onward.gap:
            findings.append(f"control lane, a read: another replica read on from the first's place as {onward}, not the last three")
        # An operator remakes a stream to change a setting that cannot be edited. Its messages are numbered from 1 again,
        # below the number each follower has reached.
        config = (await rig.request(f"$JS.API.STREAM.INFO.{CONTROL_STREAM}") or {}).get("config")
        removed = await rig.request(f"$JS.API.STREAM.DELETE.{CONTROL_STREAM}")
        made = await rig.request(f"$JS.API.STREAM.CREATE.{CONTROL_STREAM}", config)
        if not (removed or {}).get("success") or (made or {}).get("config") != config:
            findings.append(f"control lane, a stream made again: the rig could not remove and make {CONTROL_STREAM}: {removed}, {made}")
        handed = {replica: len(since(replica)) for replica in following}
        again = await _publish_control(publisher, 3, "on-a-stream-made-again")
        for replica in following:
            if not await _until(lambda r=replica: since(r)[handed[r] :] == again, 30):
                findings.append(f"control lane, a stream made again: {replica} was handed {since(replica)[handed[replica] :]} on it, not {again}")
        stale = await readers[0].read(CONTROL_STREAM, CONTROL_TOPIC, after=recent.end, limit=5)
        if not stale.gap or stale.messages or stale.end >= recent.end:
            findings.append(f"control lane, a read on a stream made again: a place past its end was answered {stale}, not a gap")
        for task in following.values():
            task.cancel()
        await asyncio.gather(*following.values(), return_exceptions=True)
        # An emptied stream keeps its numbering, so a reader that had read everything has missed nothing.
        end = (await readers[0].read(CONTROL_STREAM, CONTROL_TOPIC, after=0, limit=5)).end
        async with _emptied_by_retention(rig, CONTROL_STREAM) as staging:
            emptied = await readers[1].read(CONTROL_STREAM, CONTROL_TOPIC, after=end, limit=5)
        findings += staging
        if emptied.gap or emptied.messages or emptied.end != end:
            findings.append(f"control lane, a read of an emptied stream: a place at its end {end} was answered {emptied}, not nothing and no gap")
    return findings


@asynccontextmanager
async def _emptied_by_retention(rig: Client, stream: str) -> AsyncGenerator[list[str]]:
    """``stream`` emptied by its own age limit, which the rig shortens until the block ends: the streams refuse a purge
    (`deny_purge`). Yields what the rig could not do, complete once the block has ended."""
    config = (await rig.request(f"$JS.API.STREAM.INFO.{stream}") or {}).get("config") or {}
    age = _RETENTION_SECONDS * 1_000_000_000
    staging: list[str] = []

    async def configured(wanted: dict[str, Any]) -> None:
        answer = await rig.request(f"$JS.API.STREAM.UPDATE.{stream}", wanted) or {"error": "no answer"}
        if "error" in answer:
            staging.append(f"retention: the rig could not give {stream} an age limit of {wanted.get('max_age')} ns: {answer['error']}")

    async def held() -> int | None:
        return ((await rig.request(f"$JS.API.STREAM.INFO.{stream}") or {}).get("state") or {}).get("messages")

    try:
        await configured({**config, "max_age": age, "duplicate_window": age})
        deadline = asyncio.get_running_loop().time() + 4 * _RETENTION_SECONDS
        while (left := await held()) != 0 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.2)
        if left != 0:
            staging.append(f"retention: {stream} still holds {left} messages past {4 * _RETENTION_SECONDS} s of a {_RETENTION_SECONDS} s age limit")
        yield staging
    finally:
        await configured(config)


async def _read_once_held(
    reader: Bus, stream: str, subject: str, holds: Callable[[StreamPage], bool], *, after: int, limit: int, oldest: bool = False
) -> StreamPage:
    """Read `stream` until the page satisfies `holds`, or time runs out.

    Any server with a copy of the stream may answer, and one behind the leader lacks the newest messages or still holds
    some past their age.
    """
    deadline = asyncio.get_running_loop().time() + _REPLICA_CAUGHT_UP_WITHIN
    while True:
        page = await reader.read(stream, subject, after=after, limit=limit, oldest=oldest)
        if holds(page) or asyncio.get_running_loop().time() > deadline:
            return page
        await asyncio.sleep(0.1)


async def _publish_lineage(publisher: Bus, count: int, leg: str) -> list[str]:
    """Publish `count` events on the commit topic. Returns their ids in order."""
    published = []
    for n in range(count):
        event = _lane_event(leg=leg, committed=str(n))
        await publish_event(publisher, event, topic=LINEAGE_TOPIC, timeout_seconds=10)
        published.append(event.id)
    return published


async def _the_catalogs_commit_feed(publisher: Bus, bus: Rig, rig: Client) -> list[str]:
    """Two catalog replicas read committed events as the catalog's commit feed does, and agree on their order.

    A new reader gets the latest events or, if it asks, the oldest. A reader with a place gets what follows it, from either
    replica, and is told of a gap when events after its place are gone.
    """
    published = await _publish_lineage(publisher, 5, "commit-feed")
    async with _connected_as(bus, "catalog") as first, _connected_as(bus, "catalog") as second:
        recent = await _read_once_held(first, LINEAGE_STREAM, LINEAGE_TOPIC, lambda page: [_id_of(m) for m in page.messages] == published, after=0, limit=5)
        if [_id_of(m) for m in recent.messages] != published or recent.gap or recent.end != recent.messages[-1].sequence:
            return [f"commit feed, a read: a new reader was answered {[_id_of(m) for m in recent.messages]} (gap {recent.gap}), not the last five published"]
        onward = await _read_once_held(
            second,
            LINEAGE_STREAM,
            LINEAGE_TOPIC,
            lambda page: [_id_of(m) for m in page.messages] == published[2:],
            after=recent.messages[1].sequence,
            limit=5,
        )
        at_the_end = await second.read(LINEAGE_STREAM, LINEAGE_TOPIC, after=recent.end, limit=5)
        oldest = await _read_once_held(
            second,
            LINEAGE_STREAM,
            LINEAGE_TOPIC,
            lambda page: [m.sequence for m in page.messages][-5:] == [m.sequence for m in recent.messages],
            after=0,
            limit=500,
            oldest=True,
        )
        findings = await _a_page_across_sequences_retention_removed(publisher, first, rig, place=recent.end)
    if [_id_of(m) for m in onward.messages] != published[2:] or onward.gap or onward.end != recent.end:
        findings.append(f"commit feed, a read: another replica read on from the first's place as {onward}, not the last three")
    if at_the_end.messages or at_the_end.gap or at_the_end.end != recent.end:
        findings.append(f"commit feed, a read at the end: answered {at_the_end}, not nothing and no gap")
    held = [m.sequence for m in oldest.messages]
    if oldest.gap or held != sorted(held) or held[-5:] != [m.sequence for m in recent.messages] or held[0] > recent.messages[0].sequence:
        findings.append(
            f"commit feed, a read from the oldest: answered sequences {held} (gap {oldest.gap}), not the stream's first ending with the five published"
        )
    return findings


async def _a_page_across_sequences_retention_removed(publisher: Bus, reader: Bus, rig: Client, *, place: int) -> list[str]:
    """A reader away for longer than the stream keeps events gets the first event still there, and is told of the gap."""
    after_removed = place + len(await _publish_lineage(publisher, 3, "removed-by-retention"))
    findings: list[str] = []
    async with _emptied_by_retention(rig, LINEAGE_STREAM) as staging:
        for after, missed in ((after_removed, False), (place, True)):
            emptied = await _read_once_held(reader, LINEAGE_STREAM, LINEAGE_TOPIC, lambda page: not page.messages, after=after, limit=5)
            if emptied.gap is not missed or emptied.messages or emptied.end != after_removed:
                findings.append(f"commit feed, an emptied stream: a place at {after} of {after_removed} was answered {emptied}, not a gap of {missed}")
        kept = await _publish_lineage(publisher, 2, "kept-after-retention")
        page = await _read_once_held(reader, LINEAGE_STREAM, LINEAGE_TOPIC, lambda page: [_id_of(m) for m in page.messages] == kept, after=place, limit=5)
    findings += staging
    if [_id_of(m) for m in page.messages] != kept or not page.gap or page.messages[0].sequence <= after_removed:
        findings.append(
            f"commit feed, retention: a reader whose place it passed was answered {[_id_of(m) for m in page.messages]} (gap {page.gap}), not {kept} and a gap"
        )
    return findings


# --- an outage past nats-py's own reconnects ---------------------------------------------------------------------------


async def _a_following_lane_delivers_again_after_an_outage(bus: Rig, publisher: Bus, caplog: pytest.LogCaptureFixture) -> list[str]:
    """A replica cut off for so long that nats-py gives up gets the events it missed once the bus is back.

    It gets them once and in order, on a new connection and without a restart.
    """
    followed = _Followed()
    link = Link(bus.broker.port, bus.pki)
    findings: list[str] = []
    await link.start()
    try:
        async with _connected_as(bus, "catalog", link.url) as follower:
            following = asyncio.create_task(follower.follow(CONTROL_STREAM, CONTROL_TOPIC, followed.handle_of("follower")))
            for n in range(30):
                (latest,) = await _publish_control(publisher, 1, f"before-the-outage-{n}")
                if await _until(lambda latest=latest: followed.ids("follower")[-1:] == [latest], 2):
                    break
            else:
                findings.append("outage: the following lane handled nothing before the outage")
            began, ended, cut_at = len(followed.ids("follower")), _ended(caplog, "catalog"), len(caplog.records)
            await link.stop()
            if not await _until(lambda: _ended(caplog, "catalog") > ended, _OUTAGE_WITHIN):
                findings.append(f"outage: the seam never gave up the follower's client: {_faults(caplog, 'catalog', cut_at)}")
            controlled = await _publish_control(publisher, 3, "in-the-outage")
            await link.start()
            if not await _settles(follower, up=True, within=30):
                findings.append(f"outage: the seam did not connect again once its bus was back: {_faults(caplog, 'catalog', cut_at)}")
            if not await _until(lambda: len(followed.ids("follower")) >= began + len(controlled), 45):
                findings.append(f"outage: after it the following lane was handed {followed.ids('follower')[began:]}")
            if followed.ids("follower")[began:] != controlled:
                findings.append(f"outage: the following lane was handed {followed.ids('follower')[began:]}, not {controlled}")
            if following.done():
                findings.append("outage: the following lane ended")
            following.cancel()
            await asyncio.gather(following, return_exceptions=True)
    finally:
        await link.stop()
    return findings


# --- a session's length ------------------------------------------------------------------------------------------------


def _granted(bus: Rig, user: str) -> int:
    """How many sessions the signers granted `user`."""
    return sum(1 for d in bus.signers.decisions() if (d.event, d.user) == ("bus_session_granted", user))


def _expired(log_text: str, user: str) -> int:
    """How many of `user`'s sessions the servers ended because their time was up."""
    return sum(1 for line in log_text.splitlines() if f'/APP/user:{user}" - ->> [-ERR' in line and "User Authentication Expired" in line)


async def _ids_kept(rig: Client, stream: str, since: int) -> Counter[str]:
    """How many messages `stream` holds after sequence `since`, by message id."""
    kept: Counter[str] = Counter()
    for seq in range(since + 1, (await _last_seqs(rig)).get(stream, since) + 1):
        message = ((await rig.request(f"$JS.API.STREAM.MSG.GET.{stream}", {"seq": seq})) or {}).get("message") or {}
        kept[_headers(message).get("Nats-Msg-Id", "")] += 1
    return kept


class _Delivered(BaseModel):
    """When one event was first published and when acknowledged, if ever, and how many publishes it took."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    asked: float
    acknowledged: float | None
    publishes: int


async def _published_until_taken(session: Bus, event: CloudEvent, within: float) -> _Delivered:
    """Publish `event` under the same id until the bus takes it, for up to `within` seconds."""
    clock = asyncio.get_running_loop().time
    asked, publishes = clock(), 0
    while clock() - asked < within:
        publishes += 1
        try:
            await publish_event(session, event, topic=LINEAGE_TOPIC, timeout_seconds=5)
        except BusUnavailableError, TimeoutError:
            await asyncio.sleep(0.2)
            continue
        return _Delivered(event_id=event.id, asked=asked, acknowledged=clock(), publishes=publishes)
    return _Delivered(event_id=event.id, asked=asked, acknowledged=None, publishes=publishes)


async def _a_session_is_renewed_on_the_same_client(bus: Rig, rig: Client, caplog: pytest.LogCaptureFixture) -> tuple[list[str], dict[str, float]]:
    """A service that publishes for longer than its sessions last renews each in time and keeps its client.

    Every event is acknowledged and stored once.

    Returns:
        The findings, and the figures to log.
    """
    findings: list[str] = []
    clock, user = asyncio.get_running_loop().time, "catalog"
    since = (await _last_seqs(rig))[LINEAGE_STREAM]
    delivered: list[_Delivered] = []
    with bus.sessions_of(_SHORT_SESSION):
        async with _connected_as(bus, user, session_seconds=_SHORT_SESSION) as session:
            first, ended, granted, expired = session._client, _ended(caplog, user), _granted(bus, user), _expired(bus.broker.log_text(), user)
            began = clock()
            while clock() - began < _SESSION_LENGTHS * _SHORT_SESSION + 5:
                delivered.append(await _published_until_taken(session, _lane_event(leg="renewal", n=str(len(delivered))), 30))
                await asyncio.sleep(_PUBLISH_EVERY)
            taken = [d for d in delivered if d.acknowledged is not None]
            renewed = _granted(bus, user) - granted
            if session._client is not first or _ended(caplog, user) != ended:
                findings.append(f"renewal: the connection closed for good {_ended(caplog, user) - ended} times across {_SESSION_LENGTHS} session lengths")
            if renewed < _SESSION_LENGTHS or _expired(bus.broker.log_text(), user) != expired:
                findings.append(
                    f"renewal: {renewed} sessions granted and {_expired(bus.broker.log_text(), user) - expired} ended by the bus, not one per renewal and none"
                )
    if lost := [d.event_id for d in delivered if d.acknowledged is None]:
        findings.append(f"renewal: {len(lost)} events were never acknowledged in 30 s")
    kept = await _ids_kept(rig, LINEAGE_STREAM, since)
    if doubled := {d.event_id: kept[d.event_id] for d in taken if kept[d.event_id] != 1}:
        findings.append(f"renewal: events stored other than once: {doubled}")
    measured = {
        "renewals": float(renewed),
        "events": float(len(delivered)),
        "publishes_retried": float(sum(1 for d in taken if d.publishes > 1)),
        "longest_publish_seconds": max(d.acknowledged - d.asked for d in taken if d.acknowledged is not None),
    }
    return findings, measured


async def _a_session_it_cannot_renew_is_opened_again(bus: Rig, rig: Client, caplog: pytest.LogCaptureFixture) -> tuple[list[str], dict[str, float]]:
    """A service that loses its session while the signers are down reconnects without a restart once they are back.

    It loses the session at the renewal, and then at the session's end, because its pod was told that sessions last longer
    than they do. It reconnects with the pod's new token, and every publish that failed is then stored once.

    Returns:
        The findings, and the figures to log.
    """
    findings: list[str] = []
    measured: dict[str, float] = {}
    clock, user = asyncio.get_running_loop().time, "catalog"
    account = bus.table.users[user].service_account
    for stretch, told, lost_at in (("renewal", _SHORT_SESSION, _SHORT_SESSION - 5), ("end", _LONG_SESSION, _SHORT_SESSION)):
        since = (await _last_seqs(rig))[LINEAGE_STREAM]
        with bus.sessions_of(_SHORT_SESSION):
            pod = bus.pod(user)
            async with _connected_as(bus, user, session_seconds=told, pod=pod) as session:
                began, expired, up_at = clock(), _expired(bus.broker.log_text(), user), len(caplog.records)
                await asyncio.sleep(max(0.0, began + lost_at - 3 - clock()))
                await asyncio.to_thread(bus.signers.stop)
                rotated = bus.reviewer.issue(account)
                pod.token_file.write_text(rotated)
                staged, away_until = [], clock() + _SIGNERS_AWAY
                while clock() < away_until:
                    event = _lane_event(leg=f"staged-at-the-{stretch}", n=str(len(staged)))
                    try:
                        await publish_event(session, event, topic=LINEAGE_TOPIC, timeout_seconds=5)
                    except BusUnavailableError, TimeoutError:
                        staged.append(event)
                    await asyncio.sleep(0.5)
                if await _up(session):
                    findings.append(f"the {stretch}: the process still had a connection after its session was lost with the signers away")
                await asyncio.to_thread(bus.signers.start)
                returned = clock()
                if not await _settles(session, up=True, within=30):
                    findings.append(f"the {stretch}: the process never connected again once the signers were back: {_faults(caplog, user, up_at)}")
                    continue
                measured[f"{stretch}_without_a_connection_after_the_signers_returned_seconds"] = clock() - returned
                if bus.reviewer.reviews_of(rotated) == 0:
                    findings.append(f"the {stretch}: the new connection did not present the token the kubelet rotated in")
                if stretch == "end" and _expired(bus.broker.log_text(), user) == expired:
                    findings.append("the end: the bus did not end the session at its length")
                if not staged:
                    findings.append(f"the {stretch}: no publish failed while the process had no connection")
                late = [await _published_until_taken(session, event, 30) for event in staged]
                if unsent := [d.event_id for d in late if d.acknowledged is None]:
                    findings.append(f"the {stretch}: {len(unsent)} staged events were not delivered once the process connected again")
        kept = await _ids_kept(rig, LINEAGE_STREAM, since)
        if doubled := {event.id: kept[event.id] for event in staged if kept[event.id] != 1}:
            findings.append(f"the {stretch}: staged events stored other than once: {doubled}")
    return findings, measured


async def _a_withdrawn_key_ends_its_users_sessions(bus: Rig, caplog: pytest.LogCaptureFixture) -> list[str]:
    """Withdrawing one user's signing key ends its session and keeps it out, though the signer still grants it sessions.

    The catalog, whose sessions are signed with another key, stays connected and publishes.
    """
    findings: list[str] = []
    async with _connected_as(bus, "maintenance-worker") as withdrawn, _connected_as(bus, "catalog") as kept:
        first, ended, granted = kept._client, _ended(caplog, "catalog"), _granted(bus, "maintenance-worker")
        findings += [f"the servers did not take APP without maintenance-worker's key: {unheard}" for unheard in await bus.withdraw("maintenance-worker")]
        if not await _settles(withdrawn, up=False, within=10):
            findings.append("a withdrawn key: maintenance-worker's connection stayed up")
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            if await _up(withdrawn):
                findings.append("a withdrawn key: maintenance-worker connected again")
                break
            await asyncio.sleep(0.2)
        if _granted(bus, "maintenance-worker") <= granted:
            findings.append("a withdrawn key: the signer was never asked for maintenance-worker again, so its refusal was not the bus's")
        if not await _up(kept) or kept._client is not first or _ended(caplog, "catalog") != ended:
            findings.append("a withdrawn key: the catalog's connection, signed by its own key, did not stay up on its client")
        try:
            await publish_event(kept, _lane_event(probe="kept"), topic=LINEAGE_TOPIC, timeout_seconds=10)
        except (BusUnavailableError, TimeoutError) as exc:
            findings.append(f"a withdrawn key: the catalog could not publish: {type(exc).__name__}: {exc}")
    return findings


# --- what the run measured ---------------------------------------------------------------------------------------------


def _monitor_reads(bus: Rig, home: Path) -> list[str]:
    """An operator can look at the streams, the consumers and the account as `monitor`."""
    findings: list[str] = []
    reads = (
        ["stream", "ls"],
        ["stream", "ls", "--names"],
        ["stream", "info", "LINEAGE"],
        ["consumer", "ls", "LINEAGE"],
        ["consumer", "ls", "LINEAGE", "--names"],
        ["consumer", "info", LINEAGE_STREAM, "lane-stranger"],
        ["account", "info"],
    )
    for args in reads:
        done = bus.run_cli(list(args), "monitor", home)
        if done.returncode:
            findings.append(f"nats {' '.join(args)} as monitor exited {done.returncode}: {(done.stdout + done.stderr)[-400:]}")
    return findings


def _refusals_against_the_expected(log_text: str, bus: Rig, foreign: set[tuple[str, str]], overheard: set[tuple[str, str]], blind: set[str]) -> list[str]:
    """The servers refused every publish in `foreign` and every subscription in `overheard`, and nothing else.

    Any other refusal means that a client lacks a grant it needs. The log lines in `blind` are judged on their own, because
    that run of the stream Job was meant to be refused its consumer reads.
    """
    asked = [v for line in blind for v in violations(line) if v.subject.startswith("$JS.API.CONSUMER.INFO.")]
    seen = [(bus.mint.user_of(v.user_key), v) for v in violations("\n".join(line for line in log_text.splitlines() if line not in blind))]
    refused = {(user, v.subject) for user, v in seen if v.kind == "Publish"}
    unheard = {(user, v.subject) for user, v in seen if v.kind == "Subscription"}
    accepted = [f"{user} published {subject}, which only {sorted(PUBLISHERS.get(subject, ())) or 'nobody'} may" for user, subject in sorted(foreign - refused)]
    accepted += [f"{user} subscribed to {inbox}, the replies to another user's own connection" for user, inbox in sorted(overheard - unheard)]
    unexpected = {
        f"the broker refused {user} {v.kind.lower()} on {v.subject} (connection {v.connection})"
        for user, v in seen
        if (user, v.subject) not in foreign | overheard
    }
    asked_of = {bus.mint.user_of(v.user_key) for v in asked}
    return (
        accepted
        + sorted(unexpected)
        + ([] if asked and asked_of == {"admin"} else [f"the stream Job's blind run was refused its consumer reads as {asked_of}"])
    )


def _grants_no_call_used(log_text: str, bus: Rig, table: dict[str, Permissions], refused: set[tuple[str, str]]) -> list[str]:
    """A finding for each grant of a `DRIVEN` user that none of its calls needed. Calls in `refused` do not count."""
    calls = client_calls(log_text)
    findings: list[str] = []
    for user in sorted(DRIVEN & set(table)):
        made = {call for call in calls.get(bus.mint.who(user), set()) if (user, call.subject) not in refused}
        log.info("%s called %s", user, sorted((call.kind, call.subject) for call in made))
        findings += [f"{user} holds {grant}, which no call of its own used" for grant in unused_grants(table[user], made)]
    return findings


def _the_runs_secrets_stayed_with_the_rig(bus: Rig) -> list[str]:
    """No pod was given a seed or a user JWT, no token is in an environment, and no signer logged one.

    The services ran inside this process, so its environment is theirs.
    """
    findings = secrets_in([bus.home / "pods"], {"the test process, where the services ran": dict(os.environ)}, bus.reviewer.tokens())
    logged = bus.signers.log_text()
    return findings + [f"a signer logged a token it was asked about ({token[:4]}…)" for token in bus.reviewer.tokens() if token in logged]


@pytest.mark.asyncio
async def test_nats_admits_each_client_only_to_its_own_subjects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    tools = Tools.from_env(os.environ)
    values = _values()
    docs = render(*DEFAULT_ARGS, "-f", str(values), *RENDER_ARGS)
    retired = render(*DEFAULT_ARGS, "-f", str(values), *RENDER_ARGS, *_ARRIVAL_RETIRED)
    unheard = Permissions(publish=(LINEAGE_TOPIC, f"$JS.API.STREAM.MSG.GET.{LINEAGE_STREAM}"), subscribe=("_INBOX.>",))
    rig_grants = Permissions(publish=("$JS.API.>", "$JS.ACK.>"), subscribe=("_INBOX.>",))
    bus = Rig(tools, docs, tmp_path / "rig", sessions={UNHEARD: unheard}, static={RIG: rig_grants}, session_seconds=_LONG_SESSION)
    table = {**{user: row.permissions() for user, row in bus.rendered.users.items()}, **bus.rendered_static}
    assert table, f"the render with {values} issues no NATS user (the dev seed is absent)"
    services = _services(docs)
    findings = [
        *_lane_runs_the_charts_images(tools, docs),
        *_table_names_every_client(table, services, set(bus.rendered.users)),
        *_data_grants_beyond_the_publishers(table),
    ]
    assert findings == [], "\n".join(findings)
    monkeypatch.setattr(seam, "_RECONNECT_ATTEMPTS", _RECONNECT_ATTEMPTS)
    monkeypatch.setattr(seam, "_RECONNECT_WAIT_SECONDS", _RECONNECT_WAIT_SECONDS)
    monkeypatch.setattr(seam, "_PAUSE_SECONDS", _PAUSE_SECONDS)
    caplog.set_level(logging.WARNING, logger=seam.__name__)
    measured: dict[str, float] = {}
    bus.start()
    try:
        rig = await bus.client(RIG, answer_within=10.0)
        findings += await _a_bus_holding_events_and_other_subscribers(bus, tmp_path, rig)
        assert findings == [], "\n".join(findings)
        first_run, printed = await asyncio.to_thread(_stream_job, bus, stream_job_script(docs, bus.url), tmp_path)
        findings += [f"the declare phase, first run: {finding}" for finding in first_run]
        findings += _the_first_run_made_what_the_bus_lacked(printed, _declared(docs))
        findings += await _a_second_declare_changes_nothing(bus, docs, tmp_path, rig)
        unreadable, blind = await _the_retire_phase_removes_nothing_it_could_not_read(bus, retired, tmp_path, rig)
        findings += unreadable
        findings += await _the_retire_phase_removes_what_git_declares_no_longer(bus, retired, tmp_path, rig)
        # The next upgrade declares again after the retiring run.
        findings += [f"after the retire: {finding}" for finding in await _a_second_declare_changes_nothing(bus, retired, tmp_path, rig)]
        findings += await _a_pod_presents_only_its_token(bus)
        matrix, foreign, overheard, probes = await _publish_matrix(bus, table, rig)
        findings += matrix
        outside, refused = await _calls_outside_a_row_are_refused(probes)
        findings += outside
        foreign |= refused
        async with _connected_as(bus, "catalog") as publisher:
            findings += await _the_catalogs_control_lane(bus, publisher, rig, caplog)
            findings += await _the_catalogs_commit_feed(publisher, bus, rig)
            findings += await _a_following_lane_delivers_again_after_an_outage(bus, publisher, caplog)
        findings += await asyncio.to_thread(_monitor_reads, bus, tmp_path)
        findings += await _services_publish_as_themselves(bus, services, rig, probes)
        findings += await _a_service_outlasts_a_bus_it_cannot_reach(bus, services[0], rig, caplog)
        unheard_findings, refused_inbox = await _a_session_with_no_inbox_of_its_own_is_not_held(bus, rig, caplog)
        findings += unheard_findings
        overheard |= refused_inbox
        renewed, renewal = await _a_session_is_renewed_on_the_same_client(bus, rig, caplog)
        findings += renewed
        lost, regained = await _a_session_it_cannot_renew_is_opened_again(bus, rig, caplog)
        findings += lost
        measured |= renewal | regained
        findings += await _a_withdrawn_key_ends_its_users_sessions(bus, caplog)
        for client in [rig, *probes.values()]:
            await client.close()
    finally:
        bus.stop()
        log.warning("bus sessions measured: %s", json.dumps(measured, sort_keys=True))
    log_text = bus.broker.log_text()
    findings += _refusals_against_the_expected(log_text, bus, foreign, overheard, blind)
    findings += _grants_no_call_used(log_text, bus, table, foreign | overheard)
    findings += _the_runs_secrets_stayed_with_the_rig(bus)
    assert findings == [], "\n".join(findings)
