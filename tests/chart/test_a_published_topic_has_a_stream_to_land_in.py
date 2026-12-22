"""Every topic the chart tells a workload to publish to is captured by a stream the chart creates.

A publish no stream captures is not stored, and the workload stays healthy. Subjects are matched as NATS matches them,
since a stream may be declared over a wildcard.
"""

from tests.chart import chart_render
from tests.chart.chart_render import DEFAULT_ARGS, captures


def test_every_published_topic_is_captured_by_a_stream_the_chart_creates() -> None:
    docs = chart_render.render(*DEFAULT_ARGS)
    streams = chart_render.jetstream_streams(docs)
    topics = {
        (name, value)
        for _, _, container in chart_render.containers(docs)
        for name, value in chart_render.env_of(container).items()
        if "TOPIC" in name and value
    }
    assert topics, "no workload is told a topic, so this gate would pass on anything"

    uncaptured = sorted(f"{name}={value!r}" for name, value in topics if not any(captures(value, declared) for declared in streams.values()))

    assert not uncaptured, (
        "these workloads are told to publish to a subject NO stream captures, so the publish has "
        f"nowhere to land — add the stream in the NATS stream job or drop the topic. Streams "
        f"declared: {sorted(streams)}\n  " + "\n  ".join(uncaptured)
    )
