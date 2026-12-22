"""The object-store hook runs the lakehouse's own image, from the estate's registry and at the digest an upgrade pins, and
the development store runs the upstream RustFS image by digest, since a tag alone can be moved.
"""

from tests.chart.chart_render import containers, render, render_fixture


DIGEST = "sha256:" + "ab" * 32

#: The component of the object-store hook (`chart/templates/object-store-provisioning.yaml`).
_HOOKS = frozenset({"object-store-provisioning"})

#: A registry on the node: the chart takes any other for a real deployment, which refuses the development store.
_REGISTRY_ARGS = ("--set", "image.repository=localhost:5000")


def _hook_images(*extra: str) -> dict[str, str]:
    """`component/container` -> image for every container of the object-store hooks."""
    docs = render(*_REGISTRY_ARGS, *extra)
    hooks = tuple(
        doc for doc in docs if doc.get("kind") == "Job" and doc["spec"]["template"]["metadata"]["labels"].get("app.kubernetes.io/component") in _HOOKS
    )
    found: dict[str, str] = {}
    for workload, name, container in containers(hooks):
        found[f"{workload}/{name}"] = container["image"]
    return found


def test_the_object_store_hooks_run_the_estates_lakehouse_image_pinned_by_digest() -> None:
    tagged = _hook_images()
    components = {
        doc["spec"]["template"]["metadata"]["labels"].get("app.kubernetes.io/component") for doc in render(*_REGISTRY_ARGS) if doc.get("kind") == "Job"
    }
    assert components >= _HOOKS, f"the render carries {sorted(components & _HOOKS)} of the object-store hooks {sorted(_HOOKS)}"
    for where, image in tagged.items():
        assert image.startswith("localhost:5000/lance-rest-catalog:"), f"{where} names {image!r}, not the estate's lakehouse image"

    pinned = _hook_images("--set", f"image.digests.lance-rest-catalog={DIGEST}")
    assert set(pinned.values()) == {f"localhost:5000/lance-rest-catalog@{DIGEST}"}, pinned


def test_the_development_store_runs_its_upstream_image_by_digest() -> None:
    images = [
        container["image"]
        for doc in render_fixture("rustfs")
        if doc.get("kind") == "StatefulSet"
        for container in doc["spec"]["template"]["spec"]["containers"]
    ]
    assert images, "the rustfs fixture renders no StatefulSet"
    for image in images:
        repository, _, digest = image.partition("@")
        assert repository.split(":", 1)[0].endswith("rustfs/rustfs"), f"the store runs {image!r}, not the upstream RustFS image"
        assert digest.startswith("sha256:") and len(digest) == len(DIGEST), f"the store's image {image!r} names no content digest"
