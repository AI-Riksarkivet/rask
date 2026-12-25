"""Each telemetry export carries the pod's ServiceAccount token as its file holds it when the export is sent.

The kubelet replaces the file at 80% of the token's lifetime, so a token read once would be refused within minutes.
"""

from pathlib import Path

import pytest
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from tests.otlp_receiver import otlp_receiver


def test_every_export_carries_the_token_the_pod_holds_when_it_is_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = tmp_path / "otlp-token"
    token.write_text("first-projected-token\n")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "5")
    monkeypatch.setenv("OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER", "rask_service_account")
    monkeypatch.setenv("RASK_OTLP_TOKEN_FILE", str(token))
    with otlp_receiver() as gateway:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", gateway.url)
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter()))
        tracer = provider.get_tracer(__name__)

        with tracer.start_as_current_span("before-rotation"):
            pass
        token.write_text("rotated-projected-token\n")
        with tracer.start_as_current_span("after-rotation"):
            pass
        provider.shutdown()

    assert gateway.presented == ["Bearer first-projected-token", "Bearer rotated-projected-token"]
