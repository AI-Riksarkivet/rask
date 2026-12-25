"""Every lineage publisher and the consumer that takes its events are rendered with the topic `pubsub.topic` names.

A template that hard-coded one of them would publish where nothing reads while every pod stayed healthy. The topic is
moved off its default, so two equal defaults cannot pass.
"""

from maintenance.services import queue_wire
from tests.chart.chart_render import DEFAULT_ARGS, bus_consumers, containers, env_of, render


#: The env var that names the topic a service publishes lineage on.
_PUBLISHER_TOPIC = "RASK_LINEAGE_TOPIC"

#: The workloads that publish on it: the catalog and its rows pods (each committed write) and maintenance's worker (its passes).
_PUBLISHERS = {"Deployment/rask-catalog", "Deployment/rask-catalog-rows", "Deployment/rask-maintenance-worker"}

#: The consumer that takes the topic: maintenance's write-event lane.
_CONSUMERS = ((queue_wire.ARRIVALS_STREAM, queue_wire.ARRIVALS_CONSUMER),)


def test_every_lineage_publisher_renders_the_topic_the_declared_consumers_take() -> None:
    docs = render(*DEFAULT_ARGS, "--set", "pubsub.topic=lineage.events.moved")

    published = {workload: env[_PUBLISHER_TOPIC] for workload, _, container in containers(docs) if _PUBLISHER_TOPIC in (env := env_of(container))}
    taken = {key: bus_consumers(docs)[key]["filter_subject"] for key in _CONSUMERS}

    assert published == dict.fromkeys(_PUBLISHERS, "lineage.events.moved")
    assert taken == dict.fromkeys(_CONSUMERS, "lineage.events.moved")
