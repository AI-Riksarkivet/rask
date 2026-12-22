# 0209. The request's W3C trace is the one correlation id (2026-11-15)

**Status:** accepted.

## Context

A correlation id of rask's own, taken from a client's header, lets text a client chose reach the audit trail unchecked, and runs
beside the trace id that every telemetry tool already reads. W3C Trace Context defines `traceparent` and `tracestate` as the
carrier of a trace across HTTP, and CloudEvents' distributed tracing extension carries the same two on an event's envelope.

## Decision

1. **The request's W3C trace is the one correlation id.** It joins a request's log lines, its audit records (`audit.trace_id`,
   audit format `2.0`), its problem body's `instance`, its commits and its events. A caller's well-formed `traceparent` is
   continued. The id is correlation, never evidence: nothing grants or attributes on it. There is no `X-Request-ID`.
2. **Every request runs in a trace, whatever the deployment.** The app factory installs a tracer provider with no exporter when
   none is set, so a process that exports nothing still mints trace ids.
3. **An event carries its trace on its envelope, never in its signed data.** A relay's copy runs in the trace of the request that
   caused the event rather than starting one.
4. **A commit a catalog door makes records `rask.traceparent`** beside its other `rask.*` properties, so a commit announced late is
   announced in its request's trace. A stock client's commit carries none, and a late announcement of it runs in the reconciler's
   own trace.

## Consequences

- An event delivered late and a commit are joined to the request that caused them by one id, in the logs, the audit trail, the bus
  and the version log.
- A caller's text reaches no record unchecked, since the W3C grammar is held to.
