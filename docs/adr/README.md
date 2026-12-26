# Architecture decision records

One file per decision, `NNNN-<slug>.md`, numbered in the order the decisions were recorded, each with its rationale, so
code and docs cite a permanent record. A title keeps the label a decision was first cited by (`P1.1`, `#38b`, `#3-A`, …),
and the table below finds a record by it.

A new decision is a new file with the next number. A record a later decision changes in part is corrected in place and
names that decision. A record a later decision replaces whole, or whose subject has left this repository, is deleted: its
row stays, with the reason and the last commit that holds it.

The `**Status:**` line near a record's top, which the Status column repeats, reads **accepted** while the record describes
how the lakehouse works, and **amended** when a later record changed part of it.

A number with no row is a record wholly about a client this repository no longer holds (the compute and Ray plane, the
runners, the media plane, the annotator's labeling, the micro-frontend zones and their backend-for-frontend). It is in git
history at `64ef118a9`, the last commit that holds every client.

| ADR | Label | Decision | Status |
| --- | --- | --- | --- |
| [0001](0001-p0-1-why-e2e-stack-sh-exists-live-verify-honesty.md) | P0.1 | why e2e_stack.sh exists (live-verify honesty) | accepted |
| [0002](0002-p0-2-claim-lint-the-grep-provable-invariants.md) | P0.2 | claim-lint (the grep-provable invariants) | amended |
| 0003 | P1.1 | outbox observability (the four signals) | deleted: superseded by 0230 (last in 00ac8e85f) |
| 0004 | P1.2 | bounded, oldest-first outbox drain | deleted: superseded by 0230 (last in 00ac8e85f) |
| 0005 | P2.1 | single-base cascade write | deleted: its subject left this repository (last in 00ac8e85f) |
| 0006 | #16 | Dapr Workflow for silver-to-gold promotion | deleted: superseded by 0154 (last in 00ac8e85f) |
| 0007 | §7a | live-verification residuals | deleted: its subject left this repository (last in 00ac8e85f) |
| 0008 | §9 | feature gaps (the open backlog) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0009 | §12 | prod-hardening backlog (native switches off) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0011 |  | blob-pointer-lifecycle GC — never collect referenced artifacts | deleted: its subject left this repository (last in 00ac8e85f) |
| 0012 |  | schema-declaration + claim-check hardening | deleted: superseded by 0212 (last in 00ac8e85f) |
| 0013 |  | AGE-on-CNPG vs Lance-native-graph (the lineage-store decision) | deleted: superseded by 0231 (last in 00ac8e85f) |
| [0014](0014-control-plane-vs-data-plane-split-the-prod-cut.md) |  | Control-plane vs data-plane split (the prod cut) | amended |
| [0015](0015-3-a-per-warehouse-bucket-physical-multi-tenancy.md) | #3-A | per-warehouse bucket (physical multi-tenancy) | amended |
| [0016](0016-3-b-lance-multi-base-throughput-tiering-dr.md) | #3-B | Lance multi-base (throughput, tiering, DR) | amended |
| [0017](0017-38b-mv-lineage-is-wontfix-no-source-tables.md) | #38b | MV-lineage is WONTFIX (no source_tables) | accepted |
| [0018](0018-lance-spec-landmines.md) |  | Lance-spec landmines | accepted |
| [0019](0019-feature-gap-1-serving-blob-serving-is-a-governed-proxy-not.md) |  | FEATURE-GAP §1 (serving) — blob serving is a governed proxy, not presigned URLs | amended |
| [0020](0020-feature-gap-minor-deviations-1-7-the-spec-deviation-register.md) |  | FEATURE-GAP minor deviations #1–#7 — the spec-deviation register | accepted |
| [0021](0021-gateway-checks-where-auth-lives-2026-07-23.md) |  | Gateway checks — where auth lives (2026-07-23) | amended |
| 0022 |  | UI-operability boundaries — what deliberately has NO browser surface (2026-07-23) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0023 |  | Workflow history has no browser surface — the ALERT is the surface (2026-08-26, owner ruling) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0024 |  | Team/role administration — WONTFIX until the Keycloak sync (2026-07-23) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0026 |  | CATALOG_CONTROL wildcard masking — accepted at replicas:1 (2026-07-23) | deleted: superseded by 0207 (last in 00ac8e85f) |
| 0027 |  | control-events — broadcast + ring buffer | deleted: superseded by 0216 (last in 00ac8e85f) |
| 0028 |  | control-events — per-replica cursor boundary | deleted: superseded by 0216 (last in 00ac8e85f) |
| [0029](0029-control-events-estate-admin-scope.md) |  | control-events — estate-admin scope | accepted |
| [0031](0031-control-events-fail-open-emit-contract.md) |  | control-events — fail-open emit contract | amended |
| [0032](0032-p3b-alerting-rule-logic-proven-hermetically-the-live.md) | P3b | alerting: rule logic proven hermetically; the live transport is a drill | amended |
| [0033](0033-p4-p7-backups-structural-spofs-the-prod-answer-is.md) | P4/P7 | backups + structural SPOFs: the prod answer is externalize, not in-chart HA | amended |
| 0034 |  | Medallion tiers — hybrid physical layout (2026-07-24) | deleted: superseded by 0155 (last in 00ac8e85f) |
| 0036 |  | Ingest orchestration — Dapr Workflow IS adopted; the estate is event-driven now (2026-08-03, owner ruling) | deleted: superseded by 0154 (last in 00ac8e85f) |
| 0037 |  | The outbox is application-side, and Dapr's transactional outbox cannot replace it (2026-08-15) | deleted: superseded by 0230 (last in 00ac8e85f) |
| 0038 |  | Helm release storage: the SQL driver stands; the chart is NOT split (2026-08-15) | deleted: superseded by 0153 (last in 00ac8e85f) |
| [0039](0039-lineage-records-what-happened-to-data-an-authorization.md) |  | Lineage records what happened to DATA; an authorization denial is not a data event (2026-08-16) | accepted |
| 0040 |  | The publication verdict rides the run FACET, not the inbox pointer (2026-08-16) | deleted: superseded by 0193 (last in 00ac8e85f) |
| 0041 |  | Watch enrolment does not wait for the `platform.rask.io` CRD (2026-08-16) | deleted: superseded by 0193 (last in 00ac8e85f) |
| 0043 |  | The bell cannot carry the publication verdict, and the reason is the claim check (2026-08-16) | deleted: superseded by 0193 (last in 00ac8e85f) |
| [0044](0044-comments-carry-rationale-and-provenance-never-a-changelog.md) |  | Comments carry rationale and provenance, never a changelog of the prose (2026-08-30, owner ruling) | accepted |
| [0045](0045-the-lakehouse-cloud-native-cutover-2026-09-03-04.md) |  | The lakehouse cloud-native cutover (2026-09-03/04) | amended |
| [0046](0046-a-rename-moves-a-pointer-not-bytes-2026-09-04.md) |  | A rename moves a POINTER, not bytes (2026-09-04) | amended |
| [0047](0047-the-python-estate-audit-2026-08-07-2026-09-05.md) |  | The Python estate audit (2026-08-07 → 2026-09-05) | accepted |
| [0048](0048-a-repeating-condition-is-a-level-not-an-event-2026-08-30.md) |  | A repeating condition is a LEVEL, not an event (2026-08-30) | accepted |
| 0049 |  | Maintenance leaves the planner pod (2026-09-04) | deleted: superseded by 0162 (last in 00ac8e85f) |
| [0050](0050-is-this-governed-at-all-is-a-question-openfga-answers-in.md) |  | "Is this governed at all" is a question OpenFGA answers in one pass (2026-09-11) | amended |
| 0051 |  | Cascade repair — detection, and the repair verb (2026-09-04) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0052 |  | The compute plane is decoupled: a port, two adapters, and no engine in the platform (2026-09-04) | deleted: superseded by 0155 (last in 00ac8e85f) |
| 0053 |  | A stage runner runs a stage; nothing was ever moved (2026-09-07) | deleted: its subject left this repository (last in 00ac8e85f) |
| [0054](0054-on-a-drifted-estate-omitting-a-value-is-not-a-no-op-2026-09.md) |  | On a drifted estate, omitting a value is not a no-op (2026-09-07) | accepted |
| 0055 |  | A privileged credential has THREE halves (2026-09-07) | deleted: superseded by 0083 (last in 00ac8e85f) |
| [0056](0056-a-control-s-name-is-not-evidence-that-it-exists-2026-09-07.md) |  | A control's NAME is not evidence that it exists (2026-09-07) | accepted |
| [0057](0057-a-dependency-revert-that-leaves-the-range-open-reverts.md) |  | A dependency revert that leaves the range open reverts nothing (2026-09-07) | accepted |
| 0058 |  | A dedicated credential is a property of the TRANSPORT, not only of the service (2026-09-07) | deleted: superseded by 0207 (last in 00ac8e85f) |
| 0059 |  | Counting one plane and calling it the estate (2026-09-07) | deleted: superseded by 0207 (last in 00ac8e85f) |
| 0060 |  | An operator toggle is not evidence the resource exists (2026-09-07) | deleted: superseded by 0228 (last in 00ac8e85f) |
| [0061](0061-do-not-add-a-control-before-its-verifier-2026-09-07.md) |  | Do not add a control before its verifier (2026-09-07) | accepted |
| [0062](0062-bounding-a-read-changes-what-every-caller-of-the-unbounded.md) |  | Bounding a read changes what every caller of the unbounded contract MEANS (2026-09-07) | accepted |
| 0063 |  | The object store is MinIO, and the reason is who may call AssumeRole (2026-09-11, LH-133) | deleted: superseded by 0168 (last in 00ac8e85f) |
| 0065 |  | `RESULT` is a capability, and both stage lanes go through the port (2026-09-17) | deleted: its subject left this repository (last in 00ac8e85f) |
| [0066](0066-four-rulings-on-the-lakehouse-s-unblocked-rows-owner-2026.md) |  | Four rulings on the lakehouse's unblocked rows (owner, 2026-09-19) | amended |
| [0067](0067-the-three-mesh-headers-stay-in-the-spec-document-and-the.md) |  | The three mesh headers stay in the spec document, and the quota has no upstream precedent (owner, 2026-09-20) | amended |
| 0068 |  | The `R#` rulings are the lance-ns merge's, they were ACCEPTED in July, and three rows gated on them anyway (2026-09-20) | deleted: its subject left this repository (last in 00ac8e85f) |
| [0070](0070-four-owner-answers-and-the-reference-implementation-that.md) |  | Four owner answers, and the reference implementation that unblocked three of them (owner, 2026-09-21) | amended |
| 0071 |  | `compaction_mode` is not a measure of where bytes moved (2026-09-21) | deleted: superseded by 0162 (last in 00ac8e85f) |
| [0072](0072-a-resource-measurement-runs-outside-the-thing-it-measures.md) |  | A resource measurement runs OUTSIDE the thing it measures (2026-09-21) | accepted |
| 0073 |  | A memory bound applies at every hop, not at the layer that happens to set it (2026-09-22) | deleted: superseded by 0162 (last in 00ac8e85f) |
| [0074](0074-a-duration-is-not-evidence-of-the-mechanism-that-produced.md) |  | A duration is not evidence of the mechanism that produced it (2026-09-22) | accepted |
| 0075 |  | A producer signs for a person by DECLARING it (LH-064, owner 2026-09-24) | deleted: superseded by 0084 (last in 00ac8e85f) |
| [0076](0076-code-with-no-production-caller-is-deleted-with-the-tests.md) |  | Code with no production caller is deleted with the tests that kept it green (owner, 2026-09-25) | accepted |
| 0077 |  | A producer door on an existing resource authorizes on THAT resource (owner, 2026-09-25) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0078 |  | `GET /stage-runners` admits any signed-in caller (owner default, 2026-09-26) | deleted: its subject left this repository (last in 00ac8e85f) |
| [0079](0079-2026-09-26-phase-1-s-five-criteria-and-the-backlog-does-not.md) |  | 2026-09-26 — Phase 1's five criteria, and the backlog does not grow without the owner | accepted |
| 0080 |  | Lineage's bus consumer is durable, and a graph rebuild is an explicit step (LH-303, owner 2026-09-26) | deleted: superseded by 0231 (last in 00ac8e85f) |
| 0081 |  | `dropped_at` means "no longer catalogued at this id" (LH-144, owner scope 2026-09-27) | deleted: superseded by 0231 (last in 00ac8e85f) |
| [0082](0082-the-store-s-newest-authorization-model-decides-nothing-each.md) |  | The store's newest authorization model decides nothing; each component uses the model its image carries (LH-201, 2026-09-28) | accepted |
| [0083](0083-a-service-is-the-serviceaccount-its-projected-token-names.md) |  | A service is the ServiceAccount its projected token names (LH-220, D1, 2026-10-02) | accepted |
| [0084](0084-lineage-events-are-signed-with-ed25519-the-keys-in-the.md) |  | Lineage events are signed with Ed25519, the keys in the store (LH-064, owner 2026-10-02) | amended |
| [0085](0085-the-bus-doors-verify-lh-064-s-signatures-before-they-act-xc.md) |  | The bus doors verify LH-064's signatures before they act (XC-078 slice 1, owner 2026-10-04) | amended |
| [0086](0086-nats-authenticates-every-client-one-user-per-app-xc-078.md) |  | NATS authenticates every client, one user per app (XC-078 slices 2 and 3, owner 2026-10-04/05) | amended |
| 0087 |  | The notifications reconciler reads the whole run feed through a rung of its own (CTL-021, 2026-10-05) | deleted: superseded by 0193 (last in 00ac8e85f) |
| 0088 |  | A Ray stage run is a plan, closed by its job's report or the sweep (CP-029 S1, 2026-10-05) | deleted: its subject left this repository (last in 00ac8e85f) |
| [0089](0089-a-warehouse-in-another-object-store-is-refused-until-its.md) |  | A warehouse in another object store is refused until its credential is consumed (LH-205, 2026-10-05) | accepted |
| [0090](0090-the-client-direct-commit-holds-each-fragment-to-its-data.md) |  | The client-direct commit holds each fragment to its data files (LH-211, 2026-10-05) | amended |
| 0091 |  | The promotion review goes through the saga port (LH-226, 2026-10-05) | deleted: superseded by 0154 (last in 00ac8e85f) |
| [0092](0092-restore-serves-its-branch-and-the-branch-gate-drives-the.md) |  | restore serves its branch, and the branch gate drives the doors (LH-272, 2026-10-05) | accepted |
| [0093](0093-a-writer-cannot-rewrite-a-table-s-provenance-lh-208-2026-10.md) |  | A writer cannot rewrite a table's provenance (LH-208, 2026-10-05) | amended |
| [0094](0094-an-external-blob-base-is-authorized-per-table-and-per.md) |  | An external blob base is authorized per table and per object, and no vend grants one (LH-209, 2026-10-05) | accepted |
| [0095](0095-a-branch-s-directory-holds-only-that-branch-s-files-lh-203.md) |  | A branch's directory holds only that branch's files (LH-203, 2026-10-05) | accepted |
| [0096](0096-a-write-event-names-the-commit-the-write-made-version-ref.md) |  | A write event names the commit the write made: version, ref and branch incarnation (LH-214, 2026-10-05) | accepted |
| [0097](0097-one-dataset-location-has-one-holder-and-the-purge-spares.md) |  | One dataset location has one holder, and the purge spares bytes any id resolves to (LH-204, 2026-10-05) | amended |
| [0098](0098-a-namespace-overwrite-replaces-only-an-empty-namespace-and.md) |  | A namespace Overwrite replaces only an empty namespace, and a Skip drop finishes the trailer (LH-037, 2026-10-05) | amended |
| [0099](0099-an-overwrite-is-a-new-version-of-the-same-table-lh-242-2026.md) |  | An Overwrite is a new version of the same table (LH-242, 2026-10-05) | amended |
| [0100](0100-an-erasure-is-verified-on-bytes-index-segments-held.md) |  | An erasure is verified on bytes: index segments, held surfaces and the branch copy cap (LH-263, 2026-10-05) | amended |
| 0101 |  | A stage re-run writes what its upstream holds now, and adds a column by `id` (LH-213, 2026-10-05) | deleted: its subject left this repository (last in 00ac8e85f) |
| [0102](0102-the-sweep-is-the-one-reclaimer-lance-s-commit-path-auto.md) |  | The sweep is the one reclaimer: Lance's commit-path auto-cleanup is closed (LH-245, 2026-10-05) | amended |
| [0103](0103-every-committing-door-disarms-the-ref-first-the-sweep-is.md) |  | Every committing door disarms the ref first; the sweep is the backstop (LH-245, 2026-10-05) | accepted |
| 0104 |  | A carried blob column keeps every payload and its field metadata (LH-217, 2026-10-05) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0105 |  | A training run is a work order, and only an engine that can lose a record is resubmitted to (CP-044, 2026-10-05) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0106 |  | The stage write is one module both engines land through (CP-056 step 2, 2026-10-05) | deleted: its subject left this repository (last in 00ac8e85f) |
| [0107](0107-keep-the-catalog-diy-not-lakekeeper-gravitino-unity-or-ducklake.md) |  | Keep the catalog DIY, not Lakekeeper, Gravitino, Unity or DuckLake (2026-09-02) | amended |
| 0108 | R1, R2 | The lance-ns merge is total, and the medallion replaces rask's orchestration (R1, R2, 2026-07-24) | deleted: superseded by 0154 (last in 00ac8e85f) |
| 0110 | R4, R25 | Serialization is a projection from gold, served by its own service (R4, R25, 2026-07-24) | deleted: its subject left this repository (last in 00ac8e85f) |
| 0111 | R26 | Gold carries its lineage as a JSONB column (R26, 2026-07-28) | deleted: superseded by 0156 (last in 00ac8e85f) |
| [0114](0114-lance-ns-s-frontend-toolchain-and-zone-directory-win-r10-r11.md) | R10, R11 | lance-ns's frontend toolchain and zone directory win (R10, R11, 2026-07-27) | amended |
| [0115](0115-dagger-tracks-the-newest-release-r12-2026-07-27.md) | R12 | Dagger tracks the newest release (R12, 2026-07-27) | accepted |
| [0116](0116-the-otel-collector-is-the-only-log-shipper-r13-2026-07-27.md) | R13 | The OTel Collector is the only log shipper (R13, 2026-07-27) | amended |
| 0117 | merge decision 4, R14 | nginx is retired, and the FastAPI gateway is the in-cluster edge (merge decision 4, R14, 2026-07-24) | deleted: superseded by 0165 (last in 00ac8e85f) |
| 0118 | R19 | common merges into service-kit (R19, 2026-07-27) | deleted: superseded by 0195 (last in 00ac8e85f) |
| 0120 | R21 | One compute-lineage layer, `lineage-kit` (R21, 2026-07-27) | deleted: superseded by 0195 (last in 00ac8e85f) |
| 0121 | R23, R24 | Raw is not a catalog tier, and ingest is its own service | deleted: superseded by 0154 (last in 00ac8e85f) |
| 0123 | R28 | Storage is registered with a role | deleted: superseded by 0210 (last in 00ac8e85f) |
| [0124](0124-chart-unification-one-control-plane-each-one-object-store.md) | P4 | Chart unification: one control plane each, one object store, every hook pod labelled (P4, 2026-07-24) | amended |
| 0125 | merge decision 1 | AGE on CNPG via ImageVolume, behind its own gate | deleted: superseded by 0228 (last in 00ac8e85f) |
| 0126 | merge decisions 2–5 | The merge's other four decisions: Dex stays, zone names stay, e2e is extended, NATS HA is parked | deleted: superseded by 0193 (last in 00ac8e85f) |
| 0127 | ingest 1b | An existing Lance table enters by fragment append or the register door, never by overwrite | deleted: superseded by 0154 (last in 00ac8e85f) |
| 0128 | ingest 1c | Incremental ingest is an anti-join against bronze, on a cron | deleted: superseded by 0154 (last in 00ac8e85f) |
| 0129 | ingest 1d | Ingest needs the warehouse and namespace, never the table | deleted: superseded by 0154 (last in 00ac8e85f) |
| 0130 | ingest 2 | A manual push to bronze is an authorization policy, not a tier guard | deleted: superseded by 0211 (last in 00ac8e85f) |
| 0131 | ingest 3/4 | Annotations are derived, and readiness is the `published` tag | deleted: superseded by 0212 (last in 00ac8e85f) |
| 0132 | §10 | The two cascade heads are distinct events, and both fire | deleted: superseded by 0155 (last in 00ac8e85f) |
| 0133 | §11 | A synchronous head's trigger rides the caller-retry contract | deleted: superseded by 0155 (last in 00ac8e85f) |
| 0134 | §12 | The stage workflow review and its operator surface | deleted: superseded by 0155 (last in 00ac8e85f) |
| [0138](0138-an-erasure-rebases-a-pinning-branch-after-a-seven-day-notice.md) | D4 | An erasure releases a pinning branch or tag after a seven-day notice (2026-10-10) | amended |
| 0139 | CP-044 | Training stays in the lakehouse producer and names no engine | deleted: superseded by 0155 (last in 00ac8e85f) |
| [0141](0141-the-orphan-scan-reports-and-does-not-gate-the-purge.md) | D13 | An orphan file does not gate the trash purge (2026-10-10) | amended |
| 0142 | LH-161 | No observability backend receives the object store's root key | deleted: superseded by 0215 (last in 00ac8e85f) |
| [0143](0143-a-project-is-created-by-an-estate-admin-or-an-operator.md) | D2 | A project is created by an estate admin or an operator (2026-10-10) | amended |
| [0144](0144-storage-credentials-are-vended-to-any-authenticated-client.md) | D9 | Storage credentials are vended to any authenticated client, wherever it runs (2026-10-10) | accepted |
| 0145 | CTL-019 | The unused project admin relations are deleted | deleted: superseded by 0192 (last in 00ac8e85f) |
| [0146](0146-an-expired-drop-releases-its-grants-and-its-name.md) | LH-228 | An expired drop releases its grants and its name (2026-10-10) | amended |
| 0147 | D6 | /produce asks the catalog where bronze lives | deleted: superseded by 0154 (last in 00ac8e85f) |
| [0148](0148-classification-governs-delivery-not-column-reads.md) | LH-288 | Classification governs delivery, not column reads (2026-10-10) | accepted |
| 0149 | LH-300 | One token grammar for every door | deleted: its subject left this repository (last in 00ac8e85f) |
| [0150](0150-protection-guards-deletion-not-history-reclaim.md) | LH-300 | Protection guards deletion, not history reclaim (2026-10-10) | accepted |
| 0151 | D8 | A boot-bound secret rotates only for consumers rask owns in production | deleted: superseded by 0228 (last in 00ac8e85f) |
| 0152 | PS | service-kit ships py.typed, and skip attribution reports zeros | deleted: superseded by 0195 (last in 00ac8e85f) |
| [0153](0153-the-app-chart-is-the-product.md) | XC-085 | The app chart is the product; operators, compute and observability are prerequisites (2026-10-11) | amended |
| [0154](0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md) | LH-461 | The lakehouse runs no ingest and no workflow engine; data enters through the catalog's namespace doors (2026-10-12) | accepted |
| [0155](0155-the-medallion-is-tier-governance-in-the-catalog.md) | LH-461 | Write governance is in the catalog's write path; the lakehouse runs no stage, no training and no engine (2026-10-12) | amended |
| [0156](0156-the-audit-grilling-amends-0155.md) | LH-464 | Provenance travels in the spec's Context, and one judge decides every write (2026-10-12) | amended |
| [0157](0157-stock-clients-commit-through-managed-versioning.md) | C3 | Stock clients commit through managed versioning (2026-10-12) | amended |
| 0158 | LH-468 | Provenance is a rask service; the lineage graph is bring-your-own | deleted: superseded by 0231 (last in 00ac8e85f) |
| [0159](0159-four-owner-rulings-recorded-from-agent-memory.md) | LH-063 | A table writer writes every branch of it (2026-10-12) | amended |
| 0160 | LH-470 | The tier judge owns the write rung, and a tier is declared once | deleted: superseded by 0211 (last in 00ac8e85f) |
| 0161 | LH-466 | The tag gate runs when a version is published, so a hold is the publish door's answer | deleted: superseded by 0212 (last in 00ac8e85f) |
| [0162](0162-the-lakehouse-builds-nothing-maintenance-decides.md) | LH-467 | The lakehouse builds nothing: compaction and indexing commit through `version/create`, and maintenance decides (2026-10-15) | amended |
| [0163](0163-an-erasure-is-an-obligation-a-job-fulfils-and-the-catalog-verifies.md) | LH-493 | An erasure is an obligation a bring-your-own job fulfils and the catalog verifies (2026-10-15) | amended |
| [0164](0164-a-stock-client-commits-on-a-branch-through-create-table-version.md) | LH-490 | A stock client commits on a branch through `CreateTableVersion`; `CreateTableBranch` creates it (2026-10-15) | accepted |
| [0165](0165-the-edge-is-the-platforms-gateway-api.md) | XC-150 | The edge is the platform's Gateway: rask renders HTTPRoutes and runs no edge process (2026-10-16) | amended |
| 0166 | XC-082 | A secret read from the store is re-read on a TTL; a service's own S3 key pair is held in the store | deleted: superseded by 0169 (last in 00ac8e85f) |
| [0167](0167-the-deployed-estate-is-driven-per-deploy-not-on-a-clock.md) | XC-033 | The deployed estate is driven per deploy, not on a clock; the e2e lane runs every module it can serve (2026-10-18) | amended |
| [0168](0168-the-development-object-store-is-rustfs.md) | XC-163 | The development and CI object store is RustFS; MinIO leaves the repo (2026-10-18) | amended |
| [0169](0169-each-app-reads-only-its-own-secrets-every-sidecar-logs-in-as-itself.md) | XC-165 | Each app reads only its own secrets, and logs in to the store as its own ServiceAccount (2026-10-18) | amended |
| [0170](0170-the-catalogs-store-identity-is-its-serviceaccount.md) | XC-083 | The catalog's store identity is its ServiceAccount: its own IO and every vend are sessions its token is exchanged for (2026-10-18) | amended |
| [0171](0171-the-lakehouse-knows-no-annotation-tool.md) | XC-167 | The lakehouse knows no annotation tool, and its control lane carries only its own signed events (2026-10-18) | accepted |
| 0172 | LH-458 | A location claim's release replaces the claim it read, and nothing deletes a `_locations/` record | deleted: superseded by 0230 (last in 00ac8e85f) |
| [0173](0173-tables-and-namespaces-are-keyed-by-a-minted-uuid.md) | LH-512 | Every table and namespace is keyed by a uuid the catalog mints; no name reaches a storage path, a credential's policy or an FGA object (2026-10-21) | amended |
| 0174 | LH-529 | The provenance namespace is maintained as every table is: a declared retention, a bring-your-own compaction job, and expiry after each compaction | deleted: superseded by 0231 (last in 00ac8e85f) |
| [0175](0175-a-data-base-is-its-tables-storage.md) | LH-286 | A data base is its tables' storage: reached under the catalog's own identity, and reclaimed by maintenance (2026-10-24) | amended |
| [0176](0176-a-tables-history-is-fenced-between-reclaims-and-ref-writes.md) | LH-308 | A table's history is fenced between reclaims and ref writes (2026-10-24) | amended |
| [0177](0177-the-commit-is-the-outbox.md) | LH-497 | The commit is the outbox: every version names its author, and a lost announcement is made from the version log (2026-10-25) | amended |
| [0178](0178-an-erasure-is-held-until-every-table-derived-from-it-has-an-obligation.md) | LH-332 | An erasure is held until every table derived from its table has an obligation of its own (2026-10-26) | amended |
| [0179](0179-branch-creates-take-turns-and-leases-run-on-the-stores-clock.md) | LH-413 | Branch creates take turns, leases run on one shared clock, and edges name a branch's incarnation (2026-10-26) | amended |
| [0180](0180-no-lakehouse-run-carries-a-nominal-time.md) | LIN-002 | No lakehouse run carries a nominal time (2026-10-27) | accepted |
| [0181](0181-a-dex-client-signed-in-for-itself-is-a-machine-principal.md) | XC-174 | A client signed in for itself is a machine principal (2026-10-27) | amended |
| 0182 | LH-305 | Each catalog replica hears the control broadcast through a durable of its own | deleted: superseded by 0207 (last in 00ac8e85f) |
| [0183](0183-an-erasure-names-every-table-a-run-declared-it-read-whatever-lineage-has-recorded.md) | LH-541 | An erasure names every table a run declared it read (2026-10-28) | amended |
| [0184](0184-a-committed-file-overwritten-in-place-is-found-by-the-sweep.md) | LH-419 | A committed file overwritten in place is found by maintenance (2026-10-30) | amended |
| [0185](0185-the-catalog-reclaims-each-roots-namespace-index-and-holds-no-connection-past-it.md) | LH-251 | The catalog reclaims each root's namespace index, and holds no connection past it (2026-10-30) | accepted |
| [0186](0186-a-commit-that-lost-its-race-takes-its-refs-turn.md) | LH-259 | A commit that lost its race takes its ref's turn (2026-10-31) | amended |
| [0187](0187-a-re-announcement-is-signed-only-for-the-author-the-catalog-recorded.md) | LH-550 | A re-announcement is signed only for the author the catalog recorded authorizing the commit (2026-11-01) | amended |
| 0188 | LH-552 | A lost publication is announced from its tag; a table's lifecycle markers stay best-effort | deleted: superseded by 0205 (last in 00ac8e85f) |
| [0189](0189-the-product-chart-carries-no-engine-seam.md) | XC-182 | The product chart carries no engine seam: a bring-your-own engine is a client like any other (2026-11-01) | amended |
| 0190 | XC-188 | The notifications inbox is a client of the lakehouse's events: the lakehouse emits, a notifier delivers | deleted: superseded by 0193 (last in 00ac8e85f) |
| [0191](0191-a-rename-is-one-renamed-dataset-and-a-commit-names-its-writers-run-as-parent.md) | LH-554 | A rename is one renamed dataset, and a commit names its writer's run as its parent (2026-11-03) | amended |
| [0192](0192-a-services-roles-are-granted-at-the-catalogs-doors-scoped-to-the-tenants-it-serves.md) | LH-563 | A service's roles are grants to its own identity, scoped to the tenants it serves (2026-11-06) | amended |
| [0193](0193-the-inbox-is-retired-and-the-console-joins-the-product.md) | XC-195 | The lakehouse runs no inbox, and the console joins the product (2026-11-06) | accepted |
| [0194](0194-the-dev-estates-release-values-are-composed-from-git-alone.md) | XC-194 | The dev estate's release values are composed from git alone (2026-11-07) | amended |
| [0195](0195-the-three-kits-fold-into-one-lakehouse-library.md) | owner | The lakehouse has one library (2026-11-07) | accepted |
| [0196](0196-an-install-from-git-converges-under-argo-cd.md) | XC-164 | An install from git converges under Argo CD, and a changed input converges on the next sync (2026-11-07) | accepted |
| [0197](0197-maintenance-writes-only-under-a-vend-and-no-workload-holds-a-store-key.md) | XC-084, LH-219, LH-238 | Maintenance writes only under a vend, and no workload holds a store key (2026-11-08) | amended |
| [0198](0198-maintenance-is-driven-by-commits-and-a-clone-keeps-its-source-by-a-tag.md) | owner | Maintenance is driven by commits, and a clone keeps its source by a tag (2026-11-08) | amended |
| [0199](0199-nats-is-the-one-bus-and-the-design-review-reopens-eight-decisions.md) | owner | NATS is the one bus, and a recorded decision is judged by the four facts (2026-11-09) | amended |
| [0200](0200-the-workbench-dock-is-horizon-layout.md) | owner | The workbench's dock is horizon-layout (2026-11-11) | amended |
| [0201](0201-the-console-holds-its-api-client-and-graph-views.md) | owner | The console holds its API client and graph views (2026-11-11) | amended |
| 0202 | owner | The console has one navigation, the sidebar, and filters its lists by project in the URL in place of an active project | deleted: superseded by 0236 (last in 00ac8e85f) |
| [0203](0203-a-lakehouse-process-tells-the-truth-about-itself.md) | owner | A lakehouse process tells the truth about itself: supervised loops, readiness from memory, the caller judged before the body (2026-11-12) | accepted |
| [0204](0204-maintenances-commits-are-the-catalogs-and-its-vend-puts-nothing.md) | LH-575 | Maintenance's commits are the catalog's, and its vend puts nothing of a table (2026-11-12) | amended |
| [0205](0205-a-changes-announcements-are-filed-before-it-and-a-failed-doors-are-finished.md) | LH-576 | A change's announcements are filed before it, and a failed door's are finished by the catalog (2026-11-12) | amended |
| [0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md) | owner | The tenant stays above the warehouse, names belong to the warehouse, and the catalog converges the estate's grants (2026-11-13) | amended |
| [0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md) | XC-199 | The lakehouse runs no Dapr, and each pod asks the bus for a session with its own token (2026-11-15) | amended |
| [0208](0208-a-person-is-named-by-their-issuer-and-subject-at-any-openid-provider.md) | XC-214 | A person is named by their issuer and subject at any OpenID provider, several issuers each with idp ids of their own, a client under `<idp id>-client`; a Dex connector map is the one alternative (2026-11-15) | accepted |
| [0209](0209-the-requests-w3c-trace-is-the-one-correlation-id.md) | XC-048 | The request's W3C trace is the one correlation id: request-id is gone, every request runs in a trace, events carry it on their envelope and commits as `rask.traceparent` (2026-11-15) | accepted |
| [0210](0210-the-console-shows-what-is-there-by-its-path.md) | FE-022 | The console shows what is there, by its path: only working pages, Home from real reads, catalog objects named by path, connect snippets, a Versions tab (2026-11-15) | amended |
| [0211](0211-labels-a-project-defines-replace-tiers-and-the-run-rule-stands-alone.md) | LH-596 | Labels a project defines replace tiers, and the run rule stands alone as `rask.requires_run` (2026-11-15) | amended |
| [0212](0212-publication-goes-and-a-tables-data-contract-is-checked-on-every-commit.md) | LH-594 | The catalog publishes nothing, and a table's data contract is checked on every commit (2026-11-16) | amended |
| [0213](0213-a-projects-administrators-are-everyone-its-admin-reaches-through-its-roles.md) | LH-597 | A project's administrators are everyone its admin reaches through its roles (2026-11-16) | accepted |
| [0214](0214-the-e2e-lane-runs-the-telemetry-chain.md) | XC-208 | The e2e lane runs the telemetry chain (2026-11-16) | accepted |
| [0215](0215-each-service-exports-its-telemetry-to-the-platforms-gateway-as-itself.md) | XC-207 | Each service exports its telemetry to the platform's gateway as itself; the product chart renders no Collector (2026-11-16) | accepted |
| [0216](0216-the-events-poll-reads-the-control-stream.md) | LH-601 | The events poll reads the control stream by sequence, and any catalog replica answers it (2026-11-16) | accepted |
| [0217](0217-four-behaviours-stand-as-the-spec-the-format-and-the-load-leave-them.md) | XC-217 | Four behaviours stand as the spec, the format and the measured load leave them: no inline bytes on the query door, a tag move is last-writer-wins, no query store until listings are interactive, a merge that lost its version is planned again (2026-11-17) | accepted |
| [0218](0218-a-table-carries-no-lance-compaction-config.md) | XC-206 | A table carries no `lance.compaction.*` config: its compaction is planned from its maintenance policy (2026-11-17) | accepted |
| [0219](0219-an-endpoint-module-exports-named-routers-and-a-worker-has-no-api-tree.md) | LH-580 | An endpoint module exports named routers, one list mounts them, and a worker has no api tree (2026-11-18) | accepted |
| [0220](0220-pod-to-pod-transport-encryption-is-the-platforms.md) | LH-580 | Pod-to-pod transport encryption is the platform's; rask serves no TLS between its own pods (2026-11-18) | accepted |
| [0221](0221-protection-guards-a-tables-drop-not-its-rows.md) | XC-219 | Protection guards a table's drop, not its rows: an overwrite, a delete and a merge ask nothing of it (2026-11-20) | accepted |
| 0222 | XC-219 | Lineage verifies wherever it can: there is no unenforced deployment | deleted: superseded by 0231 (last in 00ac8e85f) |
| [0223](0223-the-console-takes-its-design-system-from-the-ui-repository.md) | FE-022 | The console takes its design system from the ui repository (2026-11-20) | accepted |
| [0224](0224-the-library-holds-what-two-services-share.md) | LH-578 | The library holds what two services share, and imports no service (2026-11-20) | accepted |
| [0225](0225-a-classifier-labels-a-tables-columns-without-holding-its-write-rights.md) | XC-209 | A classifier labels a table's columns without holding its write rights (2026-11-21) | accepted |
| [0226](0226-every-lakehouse-door-answers-the-specs-error-response.md) | LH-578 | Every lakehouse door answers the spec's ErrorResponse (2026-11-22) | amended |
| [0227](0227-a-describer-sees-without-reading-and-a-modifier-runs-the-lifecycle-without-granting.md) | LH-570 | A describer sees without reading, and a modifier runs the lifecycle without granting (2026-11-23) | accepted |
| [0228](0228-the-chart-runs-no-postgres.md) | LH-496 | The chart runs no Postgres (2026-11-23) | amended |
| [0229](0229-a-deleted-branch-is-hidden-whole-until-its-deadline.md) | LH-429 | A deleted branch is hidden whole until its deadline (2026-11-24) | amended |
| [0230](0230-the-catalogs-governance-records-live-in-postgres.md) | owner | The catalog's governance records live in Postgres (2026-11-26) | amended |
| [0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) | owner | The catalog keeps provenance, and the lakehouse runs no lineage service (2026-11-29) | accepted |
| [0232](0232-a-request-no-door-can-read-is-400-at-every-door.md) | owner | A request no door can read is 400 at every door (2026-12-06) | accepted |
| [0233](0233-the-commit-feed-is-the-integration-contract-and-the-bus-stays-internal.md) | owner | The commit feed is the integration contract, and the bus stays internal (2026-12-07) | accepted |
| [0234](0234-a-warehouses-byte-quota-is-the-platform-stores-and-a-full-store-is-answered-507.md) | owner | A warehouse's byte quota is the platform store's, and a full store is answered 507 (2026-12-07) | accepted |
| [0235](0235-the-rask-operator-declares-projects-warehouses-roles-and-grants-as-kubernetes-resources.md) | owner | The rask operator declares projects, warehouses, roles and grants as Kubernetes resources (2026-12-07) | accepted |
| [0236](0236-the-console-lives-inside-a-project.md) | owner | The console lives inside a project (2026-12-10) | accepted |
| [0237](0237-the-root-listing-narrows-its-warehouses-by-openfgas-whole-list.md) | owner | What a caller sees is read from what they hold, and a listing judges a bounded number (2026-12-20, widened 2026-12-26) | accepted |
| [0238](0238-each-tables-orphan-check-deletes-the-residue-above-its-listing-floor.md) | LH-642 | Each table's orphan check deletes the residue above its listing floor (2026-12-20) | accepted |
| [0239](0239-the-doors-that-read-or-rewrite-rows-run-in-pods-of-their-own.md) | LH-648 | The doors that read or rewrite rows run in pods of their own (2026-12-25) | accepted |
| [0240](0240-a-grant-shows-its-holder-the-project-around-it-and-who-wrote-its-tables.md) | owner | A grant shows its holder the project around it, and who wrote its tables (2026-12-26) | accepted |
