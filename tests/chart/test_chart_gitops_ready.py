"""Values whose loss a render does not show: the object store's memory, the images' registry and the trash's grace period."""

import pytest

from tests.chart.chart_render import DEFAULT_ARGS, pod_template, render, render_fixture


def test_the_object_store_does_not_inherit_the_generic_app_memory_ceiling() -> None:
    """At the generic 512Mi the development store is killed under load, and every read and write in the cluster with it."""
    stores = [doc for doc in render_fixture("rustfs") if doc.get("kind") == "StatefulSet"]
    assert stores, "the object store did not render — this test would pass vacuously"

    def _mib(quantity: str) -> int:
        text = str(quantity)
        return int(text.removesuffix("Gi")) * 1024 if text.endswith("Gi") else int(text.removesuffix("Mi"))

    for store in stores:
        for container in store["spec"]["template"]["spec"]["containers"]:
            limit = container["resources"]["limits"]["memory"]
            assert _mib(limit) >= 2048, f"the object store is capped at {limit} — it OOMKills under real load"


def test_every_image_the_release_runs_can_come_from_a_private_registry() -> None:
    """A cluster that reaches no public registry installs from a mirror: each image is a value, and each pod pulls with
    the release's credential."""
    mirror = "localhost:5000"
    docs = render(
        "--set-json",
        'imagePullSecrets=[{"name":"mirror"}]',
        "--set-json",
        'openfga.imagePullSecrets=[{"name":"mirror"}]',
        "--set",
        "objectStore.enabled=true",
        "--set",
        f"image.repository={mirror},nats.streamJobImage={mirror}/nats-box:1,postgres.waitImage={mirror}/busybox:1",
        "--set",
        f"openfga.image.repository={mirror}/openfga",
    )
    pods = {(doc["kind"], doc["metadata"]["name"]): template["spec"] for doc in docs if (template := pod_template(doc))}

    unable = {
        owner: [container["image"] for container in containers]
        for owner, spec in pods.items()
        if (containers := [*spec.get("initContainers", []), *spec["containers"]])
        and (spec.get("imagePullSecrets") != [{"name": "mirror"}] or any(not c["image"].startswith(mirror) for c in containers))
    }
    assert pods
    assert unable == {}


@pytest.mark.parametrize(
    ("flags", "grace"),
    [
        pytest.param((), "7", id="chart-default"),
        # A JSON number, as a values file carries it: `--set` keeps `0.04` a string.
        pytest.param(("--set-json", "catalog.trashGraceDays=0.04"), "0.04", id="a-fraction-of-a-day"),
    ],
)
def test_the_recoverable_drop_plane_is_actually_wired_into_the_catalog(flags: tuple[str, ...], grace: str) -> None:
    """With no grace period a drop destroys the bytes at once and nothing can be undropped, which is also what a fraction of
    a day truncated to an integer would give."""
    for doc in render(*DEFAULT_ARGS, *flags):
        if doc.get("kind") != "Deployment":
            continue
        for container in doc["spec"]["template"]["spec"]["containers"]:
            if container["name"] != "catalog":
                continue
            env = {e["name"]: e.get("value") for e in container.get("env", [])}
            assert env.get("LANCE_TRASH_GRACE_DAYS") == grace, "the grace period never reaches the catalog as set"
            return
    raise AssertionError("no catalog container rendered — this test would pass vacuously")
