"""An OTLP/HTTP gateway on loopback that keeps what it is sent, for a test of what a process exports."""

import gzip
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord
from opentelemetry.proto.metrics.v1.metrics_pb2 import Metric
from opentelemetry.proto.trace.v1.trace_pb2 import Span


class OtlpReceiver:
    """What the gateway at `url` was sent so far. It answers a GET of any path 200, as a service that is up."""

    def __init__(self) -> None:
        self.url = ""
        #: The `Authorization` header of each export, in the order they came.
        self.presented: list[str | None] = []
        self._traces: list[ExportTraceServiceRequest] = []
        self._metrics: list[ExportMetricsServiceRequest] = []
        self._logs: list[ExportLogsServiceRequest] = []

    def take(self, path: str, body: bytes) -> None:
        kept: dict[str, tuple[Callable[[], Any], list[Any]]] = {
            "/v1/traces": (ExportTraceServiceRequest, self._traces),
            "/v1/metrics": (ExportMetricsServiceRequest, self._metrics),
            "/v1/logs": (ExportLogsServiceRequest, self._logs),
        }
        kind, exports = kept[path]
        message = kind()
        message.ParseFromString(body)
        exports.append(message)

    @property
    def spans(self) -> list[Span]:
        return [span for export in self._traces for resource in export.resource_spans for scope in resource.scope_spans for span in scope.spans]

    @property
    def metrics(self) -> list[Metric]:
        return [metric for export in self._metrics for resource in export.resource_metrics for scope in resource.scope_metrics for metric in scope.metrics]

    @property
    def records(self) -> list[tuple[str, LogRecord]]:
        """Each log record with the name of its logger."""
        return [
            (scope.scope.name, record)
            for export in self._logs
            for resource in export.resource_logs
            for scope in resource.scope_logs
            for record in scope.log_records
        ]


@contextmanager
def otlp_receiver() -> Generator[OtlpReceiver]:
    """Serve a receiver on a loopback port during the block."""
    receiver = OtlpReceiver()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._answer()

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            receiver.take(self.path, gzip.decompress(body) if self.headers.get("Content-Encoding") == "gzip" else body)
            receiver.presented.append(self.headers.get("Authorization"))
            self._answer()

        def _answer(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    receiver.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield receiver
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
