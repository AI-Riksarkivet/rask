"""The OpenFGA migration Job is named by a digest of its own spec, so an upgrade creates and runs a new one only when the
image, the datastore or the arguments change."""

from tests.chart.chart_render import DEFAULT_ARGS, render


def _migrations(*extra: str) -> list[dict]:
    return [doc for doc in render(*DEFAULT_ARGS, *extra) if doc.get("kind") == "Job" and "openfga-migrate" in doc["metadata"]["name"]]


def test_the_migration_is_renamed_by_a_change_to_what_it_runs_and_by_nothing_else() -> None:
    [baseline] = _migrations()
    [unrelated] = _migrations("--set", "catalog.maxConcurrentWrites=3")
    [new_image] = _migrations("--set", "openfga.image.tag=v1.18.4")

    name = baseline["metadata"]["name"]
    assert (unrelated["metadata"]["name"], new_image["metadata"]["name"] != name) == (name, True)
    assert (baseline["metadata"].get("annotations"), baseline["spec"].get("ttlSecondsAfterFinished")) == (None, None), (
        "a hook runs on every sync whatever its name, and a reaped Job is created and run again by the next upgrade"
    )
