"""The events: what the lakehouse's services publish and take on the bus (ADR 0224).

The bus seam (`bus`, with a delivery and the reading of its body in `bus_delivery` and its instruments in `bus_metrics`), the
CloudEvents envelope each event rides in (`cloud_events`), the catalog's control lane (`control_events`,
`control_emit`), the lineage lane's facets and identity (`lineage_events`), the OpenLineage builders and models
(`openlineage`), what a lane counts of the events it did not get onto the bus (`undelivered`), and the Ed25519 signing
and verifying seam a verifying door reads (`signing`, `published_keys`, `door_verdict`, `signature_doors`).

The group imports the rest of the library and the rest imports none of it: the bus's readiness dependency is built here
(`bus.bus_dependency`), on the process's `Dependency` type, and `.importlinter` holds that. Nothing is exported here: an
importer names the module that defines what it uses.
"""
