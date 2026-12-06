"""The authorization model's hook logs at the level the release names, as every lakehouse process does.

The hook writes the model before an upgrade's new pods start ([[LH-201]]): a service resolves the model its image carries
at boot, so a model written after the upgrade does not exist when that image's pods start, and they wait and then fail
closed. Its `pre-upgrade` and `post-install` annotation is a literal of `chart/templates/openfga-model.yaml` no value
changes; what a value moves is the level it logs at.
"""

from tests.chart.chart_render import DEFAULT_ARGS, env_of, render


def test_the_model_hook_logs_at_the_release_log_level() -> None:
    jobs = [
        doc
        for doc in render(*DEFAULT_ARGS, "--set-string", "observability.logLevel=ERROR")
        if doc.get("kind") == "Job" and doc["metadata"]["name"].endswith("-openfga-model")
    ]
    assert len(jobs) == 1, f"the render holds {len(jobs)} openfga-model Jobs"
    [container] = jobs[0]["spec"]["template"]["spec"]["containers"]

    assert env_of(container).get("RASK_LOG_LEVEL") == "ERROR"
