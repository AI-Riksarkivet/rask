"""Lineage microservice — the OpenLineage intake, its record and the table-level edge list (ADR 0158).

A sibling service to the catalog: it records the OpenLineage events the catalog and every pipeline emit as rows
of Lance tables in the catalog's provenance namespace, and forwards every event to a configured graph backend. The
commit feed a follower reads is the catalog's door (``GET /management/v1/commit-events``, ADR 0231). A table's upstream and downstream are the catalog's doors (ADR 0231).
See ``docs/LINEAGE.md``.
"""
