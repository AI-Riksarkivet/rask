# 0154. The lakehouse runs no ingest and no workflow engine; data enters through the catalog's namespace doors (2026-10-12)

**Status:** accepted. Owner: "Ofc ingest should be out"; compute is "BYO and aswel workflow engine/orchestration".

## Context

Fetching source bytes, fanning work out and orchestrating a run are compute and orchestration, not governance, and the
lakehouse is coupled to neither.

The Lance Namespace specification already defines how a client puts data into a table (`lance_docs/ns_catalog/spec.yaml`):
`CreateTable`, `InsertIntoTable` and `MergeInsertIntoTable` take an Arrow IPC body, `DeclareTable` with
`vend_credentials` lets a client write Lance files to storage itself and commit them, and `RegisterTable` governs an
existing dataset where it lies and moves no rows. The catalog serves all of them and announces every committed write,
which is what a consumer needs to start its own work.

## Decision

- **The lakehouse's only way in is the catalog's namespace doors.** No lakehouse service fetches source bytes, lists an
  external store, or writes a governed table except through the catalog.
- **Ingest is a client job on bring-your-own compute.** It holds its own source adapters, writes through the catalog's
  doors or with vended credentials, is started by its deployer's scheduler, and authenticates as an identity of its own.
- **The lakehouse hosts no workflow engine.** What must survive a restart is a record with a due time that a timer reads.
- A seed for development and the test lanes writes through the catalog's doors like any other client.

## Consequences

Data reaches the lakehouse only from a client that speaks the namespace doors. rask ships no adapter for any source.
