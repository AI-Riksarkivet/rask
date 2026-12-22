# 0066. Four rulings on the lakehouse's unblocked rows (owner, 2026-09-19)

**Status:** accepted, amended by [ADR 0238](0238-each-tables-orphan-check-deletes-the-residue-above-its-listing-floor.md)
(residue above a table's listing floor is deleted by its orphan check),
[ADR 0154](0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md) (the ingest door one ruling was about is gone) and
[ADR 0144](0144-storage-credentials-are-vended-to-any-authenticated-client.md) (credentials are vended to clients outside
the cluster too). Two of the four rulings stand.

## Reconcile may write, and dry-run comes first

**Decision.** Maintenance has a repair pass that acts on the drift report. It is a dry run by default, and deleting drift
is opt-in. Beside it is an additive rebuild of the authorization tuples the catalog's registries justify. Detection and
repair are separate modules, so detection stays provably read-only.

**Why.** Without it the estate can detect a lost tuple and not recover from the loss. The rebuild only writes tuples a
registry record already justifies, so it widens no access: it restores a warehouse's edge to its project and re-grants
nothing, since a registry does not record a revocation. Deletion is the half that can destroy, which is why it is
previewed and never the default.

## General compression is opt-in per table

**Decision.** The catalog sets no `lance-encoding:compression` scheme on a create. A create may pass the
`lance-encoding:*` knobs as properties, and the door refuses 400 any value Lance cannot honour and stamps each knob on
the fields it acts on (`catalog.core.encoding`).

**Why.** Lance already applies FSST to variable-width data, bitpacking to integers and RLE to low-cardinality columns.
General compression runs after those, and on small values its frame costs more than it saves. Measured on a table of
`{id, payload, stage}` with 8 MiB of payload held constant:

| value size (bytes) | lz4 vs none | zstd vs none |
| ---: | ---: | ---: |
| 128 | +53.8% | +1.8% |
| 256 | +78.2% | +78.2% |
| 512 | +30.2% | +30.2% |
| 1,024 | −2.3% | −2.3% |
| 2,048 | −20.7% | −20.7% |
| 4,096 | −27.8% | −27.8% |

Above 32 KiB the setting changes nothing, because Lance compresses there by itself
(`lance_docs/lance/format/file/encoding.md` § General).

The catalog does not know a table's value sizes, so one scheme for every table would decide a workload's physical layout
on evidence the catalog does not have.
