"""Lineage microservice — the OpenLineage intake, the commit feed and the table-level edge list (ADR 0158).

A sibling service to the catalog: it records the OpenLineage events the catalog and every pipeline emit as rows
of Lance tables in the catalog's provenance namespace, serves the feed forward (``GET /events``), and forwards every
event to a configured graph backend. A table's upstream and downstream are the catalog's doors (ADR 0231).
See ``docs/LINEAGE.md``.
"""
