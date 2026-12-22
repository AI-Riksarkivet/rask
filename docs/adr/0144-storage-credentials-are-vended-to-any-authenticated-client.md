# 0144. Storage credentials are vended to any authenticated client, wherever it runs (2026-10-10)

**Status:** accepted.

## Context

The namespace spec lets DescribeTable and DeclareTable vend credentials, and the client hands the returned
`storage_options` to Lance unchanged (`lance_docs/ns_catalog/spec.yaml`). So the endpoint in them must be one the client
can reach, wherever it runs, and the address the catalog mints a credential at need not be.

## Decision

- Any authenticated, authorized client, including a query engine outside the cluster, may receive short-lived vended
  credentials and read the bytes directly. The spec leaves who may receive them to the implementation.
- The STS endpoint the catalog mints at and the store endpoint a credential names are separate settings
  (`vending.endpoint`, `LANCE_S3_VENDED_ENDPOINT`; empty means the catalog's own store endpoint).

## Consequences

- Off-cluster readers are not funnelled through the catalog's data operations.
- A deployment that serves clients outside its cluster sets the vended endpoint to an address they can reach.
