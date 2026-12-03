"""Emission must be REAL in a rendered production config — not merely configured somewhere.

A lineage plane fails silently by construction: every emitter in this repo logs and swallows on the
error path, so a misrouted event produces a green deployment, a healthy pod, and an empty graph.
Nothing about the running system distinguishes "no lineage was emitted" from "nothing has happened
yet". That is why the wiring has to be asserted at render time rather than observed at runtime.

The lakehouse's producers publish on the bus, each on a connection of its own: the catalog (each committed write) and
maintenance (its run reports) on the topic their ``RASK_LINEAGE_TOPIC`` names. What takes them inside the release is a
durable consumer the stream Job declares, filtered to one subject: maintenance's write-event lane; the catalog's commit
feed reads the stream by sequence. A publisher's topic and the consumer's filter are each rendered from ``pubsub.topic``,
and a template that stopped deriving one of them from it would publish where no consumer reads while every pod stays
healthy.

Asserted against the render rather than values.yaml, because the rendered manifest is what runs, and with the topic
moved off its default, so two equal defaults cannot pass for one derivation.
"""

from maintenance.services import queue_wire
from tests.chart.chart_render import DEFAULT_ARGS, bus_consumers, containers, env_of, render


#: The env var that names the topic a service publishes lineage on.
_PUBLISHER_TOPIC = "RASK_LINEAGE_TOPIC"

#: The workloads that publish on it: the catalog (each committed write) and maintenance's worker (its passes).
_PUBLISHERS = {"Deployment/rask-catalog", "Deployment/rask-maintenance-worker"}

#: The consumer that takes the topic: maintenance's write-event lane.
_CONSUMERS = ((queue_wire.ARRIVALS_STREAM, queue_wire.ARRIVALS_CONSUMER),)


def test_every_lineage_publisher_renders_the_topic_the_declared_consumers_take() -> None:
    docs = render(*DEFAULT_ARGS, "--set", "pubsub.topic=lineage.events.moved")

    published = {workload: env[_PUBLISHER_TOPIC] for workload, _, container in containers(docs) if _PUBLISHER_TOPIC in (env := env_of(container))}
    taken = {key: bus_consumers(docs)[key]["filter_subject"] for key in _CONSUMERS}

    assert published == dict.fromkeys(_PUBLISHERS, "lineage.events.moved")
    assert taken == dict.fromkeys(_CONSUMERS, "lineage.events.moved")
