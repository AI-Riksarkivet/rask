# 0141. An orphan file does not gate the trash purge (2026-10-10)

**Status:** accepted, amended by [ADR 0238](0238-each-tables-orphan-check-deletes-the-residue-above-its-listing-floor.md):
the clause that rask deletes no file Lance's cleanup will not reclaim is withdrawn, and a table's orphan check deletes
the transaction and deletion files a losing commit stranded.

## Context

A purge gated on the orphan report lets one stray file on one table hold every dropped table's purge. The purge deletes
the bytes under one trashed location, and what is unreferenced inside a live table changes nothing about which bytes
those are.

## Decision

Unreferenced files are no part of the purge's gate (`maintenance.services.purge.report_is_clean`). The gate stays on the
facts that decide which bytes go: the registries, the buckets and the catalog's listings.

## Consequences

A stray file blocks no purge. It is reported for the table that holds it.
