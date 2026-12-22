# 0214. The e2e lane runs the telemetry chain (2026-11-16)

**Status:** accepted. It replaces decision 3 of
[ADR 0167](0167-the-deployed-estate-is-driven-per-deploy-not-on-a-clock.md). The Collector the lane reads behind is the
observability fixture's ([ADR 0215](0215-each-service-exports-its-telemetry-to-the-platforms-gateway-as-itself.md)).

## Context

An alert rule is right only if the signal that leaves a service, crosses the gateway and lands in a store carries the name the rule
selects. promtool proves a rule's logic on synthetic series, and an in-memory reader proves what a service records; neither reads a
real export. A wrong series name leaves every rule over it silent.

## Decision

1. **The e2e lane installs the observability fixture and renders rask exporting to it.** The empty-cluster install keeps the chain
   off.
2. **The lane runs the `observability` suite.** The suite's claims stay about rask's own signals, and the store is where they are
   read.

## Consequences

- The lane runs four more pods.
- A change to a metric's name, unit or label that the suite reads fails on push.
- A platform on another store changes the fixture and the suite's reads together. rask's services name no store.

## Considered options

- **Read telemetry back per deploy only:** nothing on push would prove the path the alert rules depend on. The lane already stands
  in for every other platform service with its fixture, and the store is no different in kind.
- **A Dagger lane with a Collector and a store as services:** it runs the Collector outside Kubernetes, so it cannot prove the pod
  log leg.
