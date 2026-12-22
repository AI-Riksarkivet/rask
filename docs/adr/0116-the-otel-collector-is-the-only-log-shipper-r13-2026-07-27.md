# 0116. The OTel Collector is the only log shipper (R13, 2026-07-27)

**Status:** accepted, amended by [ADR 0215](0215-each-service-exports-its-telemetry-to-the-platforms-gateway-as-itself.md):
the Collector is the platform's, and in development the observability fixture's.

**Decision.** One OpenTelemetry Collector ships every pod log, through its filelog receiver, over standard OTLP. No second
shipper such as Vector runs beside it.

**Why.** Two shippers write two log tables with two retention settings.
