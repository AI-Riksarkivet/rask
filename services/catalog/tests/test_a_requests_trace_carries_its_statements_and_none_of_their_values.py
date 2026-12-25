"""A catalog request's trace carries the statements it ran on the catalog's database, and none of the values they bound.

The values are people's names, emails and searches, and a span leaves the process for the telemetry gateway. Postgres
quotes them in the text of a refusal, so that text must not travel either.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from lance_namespace import InternalError
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy.dialects.postgresql import insert
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import get_settings
from catalog.core.rows import PrincipalRow
from lakehouse.database import Database
from tests.control_emitter_double import ControlEmitterDouble


NAME = "Alice Andersson"
EMAIL = "alice.andersson@example.com"


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    """Every span the process ends while the test runs. The tracer provider is the process's, so the exporter is shut at the
    end and keeps nothing of a later test."""
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        trace.set_tracer_provider(TracerProvider())
    provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    yield exporter
    exporter.shutdown()


def _database_spans(ended: tuple[ReadableSpan, ...]) -> list[ReadableSpan]:
    return [span for span in ended if span.kind is SpanKind.CLIENT and {"db.system", "db.system.name"} & set(span.attributes or {})]


def _carried(span: ReadableSpan) -> str:
    """All a span says of itself as text: its name, its attributes and its status."""
    return f"{span.name} {dict(span.attributes or {})} {span.status.description or ''}"


def test_a_request_through_the_public_prefix_is_traced_by_the_route_it_reached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spans: InMemorySpanExporter
) -> None:
    """The platform's Gateway forwards the public prefix, which the catalog strips. Spans are grouped by route, so a request
    with the prefix has to be named as one without it."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path),
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_PUBLIC_PATH_PREFIX": "/api/catalog",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        answers = [client.get(path).status_code for path in ("/api/catalog/v1/namespace/$/list", "/v1/namespace/$/list")]

    served = [(span.name, (span.attributes or {}).get("http.route")) for span in spans.get_finished_spans() if span.kind is SpanKind.SERVER]
    assert (answers, served) == ([200, 200], [("GET /v1/namespace/{id}/list", "/v1/namespace/{id}/list")] * 2)


def test_a_requests_statements_are_spans_of_its_trace_carrying_no_value_they_bound(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    spans: InMemorySpanExporter,
) -> None:
    catalog, _ = administered

    answered = catalog.client.get("/management/v1/me", headers=catalog.bearer("alice", name=NAME, email=EMAIL, email_verified=True))

    ended = spans.get_finished_spans()
    served = [span for span in ended if span.kind is SpanKind.SERVER and "/management/v1/me" in span.name]
    assert (answered.status_code, len(served)) == (200, 1), answered.text
    request_trace = served[0].context.trace_id
    statements = [span for span in _database_spans(ended) if span.context.trace_id == request_trace]
    statement_text = " ".join(str((span.attributes or {}).get("db.statement", "")) for span in statements)
    assert ("INSERT" in statement_text or "UPDATE" in statement_text, [span for span in ended if NAME in _carried(span) or EMAIL in _carried(span)]) == (
        True,
        [],
    )


def test_a_backend_call_is_a_failed_span_only_when_the_door_answers_a_fault(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    spans: InMemorySpanExporter,
    tmp_path: Path,
) -> None:
    """The backend raises an `InternalError` both for a column the caller misspelt and for a data file it cannot read."""
    catalog, _ = administered
    assert catalog.create_in_the_estate("root", "db").status_code == 200
    catalog.create_table("root", "lance_catalog$db$t")
    spans.clear()

    def answered(path: str, **body: object) -> int:
        return catalog.client.post(path, json=body, headers=catalog.bearer("root")).status_code

    query = {"vector": {"single_vector": []}, "k": 1}
    statuses = [answered("/v1/namespace/lance_catalog$none/describe"), answered("/v1/table/lance_catalog$db$t/query", **query, filter="absent > 1")]
    for data_file in tmp_path.rglob("data/*.lance"):
        if "__manifest" not in data_file.parts:  # the directory's own table, through which every name is found
            data_file.write_bytes(b"torn")
    statuses.append(answered("/v1/table/lance_catalog$db$t/query", **query, filter="id > 0"))

    ended = [
        (span.name, span.status.status_code, span.status.description, (span.attributes or {}).get("error.type"), span.events)
        for span in spans.get_finished_spans()
        if span.name in {"catalog.describe_namespace", "catalog.query_table"}
    ]
    assert (statuses, ended) == (
        [404, 404, 500],
        [
            ("catalog.describe_namespace", StatusCode.UNSET, None, None, ()),
            ("catalog.query_table", StatusCode.UNSET, None, None, ()),
            ("catalog.query_table", StatusCode.ERROR, "InternalError", "InternalError", ()),
        ],
    )


def test_a_refused_statements_span_and_logged_error_name_its_failure_and_not_the_value_it_quotes(spans: InMemorySpanExporter, catalog_pool: Database) -> None:
    """A door logs the error with its traceback and its whole chain, so it is read here as a log formatter prints it."""

    async def recorded_twice(session: AsyncSession) -> None:
        for _ in range(2):
            await session.exec(insert(PrincipalRow).values(principal=EMAIL, kind="person", deleted_by=EMAIL))

    with pytest.raises(InternalError) as raised:
        catalog_pool.write_blocking(recorded_twice)

    logged = logging.Formatter().formatException((raised.type, raised.value, raised.tb))
    refused = [span for span in _database_spans(spans.get_finished_spans()) if span.status.status_code is StatusCode.ERROR]
    assert ([(span.status.description, EMAIL in _carried(span)) for span in refused], str(raised.value), EMAIL in logged) == (
        [("UniqueViolation (SQLSTATE 23505)", False)],
        "the catalog's database refused: UniqueViolation (SQLSTATE 23505)",
        False,
    )
