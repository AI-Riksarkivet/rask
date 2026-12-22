"""The Job that writes the authorization model logs at the level the release names, as every lakehouse process does."""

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
