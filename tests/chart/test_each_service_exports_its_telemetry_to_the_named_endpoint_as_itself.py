"""Each lakehouse service sends its telemetry to the endpoint the deployer names, presenting its own ServiceAccount token,
at the log level the deployer names.

The file `RASK_OTLP_TOKEN_FILE` names must lie in a token volume of the named audience mounted into the same container, or
the platform's gateway refuses every export.
"""

import posixpath
from collections.abc import Iterable
from typing import Any

import pytest

from tests.chart import chart_render
from tests.chart.chart_render import DEFAULT_ARGS, PROD_ARGS


_ENDPOINT = "https://otlp.platform.example"
_AUDIENCE = "platform-otlp"
_NAMED = (
    "--set", "observability.enabled=true",
    "--set-string", f"observability.export.endpoint={_ENDPOINT}",
    "--set-string", f"observability.identity.audience={_AUDIENCE}",
    "--set-string", "observability.logLevel=WARNING",
)  # fmt: skip
#: How the SDK samples, joins, packs, sends and counts what a service records. The app instruments FastAPI, SQLAlchemy and
#: its own process itself.
_SDK = {
    "OTEL_PYTHON_DISABLED_INSTRUMENTATIONS": "fastapi,sqlalchemy,system_metrics",
    "OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED": "true",
    "OTEL_TRACES_SAMPLER": "always_on",
    "OTEL_PROPAGATORS": "tracecontext",
    "OTEL_EXPORTER_OTLP_COMPRESSION": "gzip",
    "OTEL_METRIC_EXPORT_INTERVAL": "15000",
    "OTEL_SEMCONV_STABILITY_OPT_IN": "http",
}
_DIGEST = f"sha256:{'0123456789abcdef' * 4}"


def test_every_instrumented_process_exports_to_the_named_endpoint_with_its_own_projected_token_at_the_named_level() -> None:
    docs = chart_render.render(*DEFAULT_ARGS, *_NAMED)
    pods = {f"{doc['kind']}/{doc['metadata']['name']}": doc["spec"]["template"]["spec"] for doc in docs if doc.get("kind") == "Deployment"}

    found = {}
    for workload, pod in pods.items():
        audiences = {
            volume["name"]: source["serviceAccountToken"].get("audience")
            for volume in pod.get("volumes") or []
            for source in (volume.get("projected") or {}).get("sources") or []
            if "serviceAccountToken" in source
        }
        for container in pod["containers"]:
            if "opentelemetry-instrument" not in (container.get("args") or []):
                continue
            env = {e["name"]: e.get("value") for e in container.get("env") or []}
            token = env.get("RASK_OTLP_TOKEN_FILE") or ""
            mounted = [audiences.get(m["name"]) for m in container.get("volumeMounts") or [] if posixpath.dirname(token) == m["mountPath"].rstrip("/")]
            found[f"{workload}/{container['name']}"] = (
                env.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
                env.get("OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER"),
                mounted,
                env.get("RASK_LOG_LEVEL"),
                {name: env.get(name) for name in _SDK},
            )

    assert found == dict.fromkeys(
        ("Deployment/rask-catalog/catalog", "Deployment/rask-catalog-rows/catalog", "Deployment/rask-maintenance-worker/worker"),
        (_ENDPOINT, "rask_service_account", [_AUDIENCE], "WARNING", _SDK),
    )


@pytest.mark.parametrize(
    ("lakehouse_image", "operator_image", "version"),
    [
        pytest.param("image.tags.lance-rest-catalog=2026.12.1", "image.tag=2026.12.1", "2026.12.1", id="a-tag"),
        pytest.param(f"image.digests.lance-rest-catalog={_DIGEST}", f"image.digest={_DIGEST}", _DIGEST, id="a-digest"),
    ],
)
def test_each_image_that_exports_names_its_own_build_as_the_version_and_sends_at_one_pace(lakehouse_image: str, operator_image: str, version: str) -> None:
    """The lakehouse's version is its image's and the operator's is its own, so a release that moves one shows which."""
    # The registry's port is a colon that is no tag's.
    registry = ("--set-string", "image.repository=registry.example:5000/rask")
    lakehouse = chart_render.render(*PROD_ARGS, *_NAMED, *registry, "--set-string", lakehouse_image)
    operator = chart_render.render_operator(
        "--set-string", f"observability.endpoint={_ENDPOINT}", "--set-string", "observability.environment=prod", "--set-string", operator_image
    )

    named = {
        "OTEL_RESOURCE_ATTRIBUTES": f"service.namespace=rask,deployment.environment.name=prod,service.version={version}",
        "OTEL_METRIC_EXPORT_INTERVAL": "15000",
        "OTEL_EXPORTER_OTLP_COMPRESSION": "gzip",
    }
    exporting = _exporting(lakehouse) | _exporting(operator)
    assert {workload: {name: env.get(name) for name in named} for workload, env in exporting.items()} == dict.fromkeys(
        ("Deployment/rask-catalog", "Deployment/rask-catalog-rows", "Deployment/rask-maintenance-worker", "Deployment/rask-operator"), named
    )
    # Without it the Go SDK counts nothing it loses. The Python SDK's own switch is in `_SDK`.
    assert exporting["Deployment/rask-operator"].get("OTEL_GO_X_OBSERVABILITY") == "true"


def _exporting(docs: Iterable[dict[str, Any]]) -> dict[str, dict[str, str | None]]:
    """The environment of each Deployment's container that states its resource attributes."""
    return {
        f"{doc['kind']}/{doc['metadata']['name']}": env
        for doc in docs
        if doc.get("kind") == "Deployment"
        for container in doc["spec"]["template"]["spec"]["containers"]
        if "OTEL_RESOURCE_ATTRIBUTES" in (env := {e["name"]: e.get("value") for e in container.get("env") or []})
    }
