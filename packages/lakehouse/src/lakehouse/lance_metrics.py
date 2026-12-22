"""Lance's own IO metrics, registered on OpenTelemetry's global meter provider."""

import logging

from lance.otel import instrument_lance_metrics


log = logging.getLogger(__name__)


def register_lance_metrics() -> bool:
    """Register Lance's metrics, and return whether that worked; a failure is logged, never raised.

    Call it once per process, after the meter provider is set.
    """
    try:
        instrument_lance_metrics()
    except Exception as exc:
        log.warning("lance_metrics_instrument_failed", extra={"error": str(exc)}, exc_info=exc)
        return False
    log.info("lance_metrics_instrumented")
    return True


__all__ = ["register_lance_metrics"]
