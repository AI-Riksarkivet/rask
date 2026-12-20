# Architecture decision records

One numbered file per decision, each with its rationale, so code and docs cite a permanent record.
The earliest records came out of two goal-tracking logs (`GOAL-prove-it.md`, `DESIGN-catalog-parity.md`);
only the decisions other files cite were kept, not the day-by-day tracking. A record's title keeps its
original label (`P1.1`, `#38b`, `#3-A`, …), so a citation by label finds it through the table below.

Each record is one numbered file, `NNNN-<slug>.md`, numbered in the order the decisions were
recorded; the title keeps the original label. A new decision is a new file with the next number,
and the history the comment rule in `CLAUDE.md` keeps out of code comments is recorded here.
Records 0107–0137 are decisions that were made in architecture documents, audits and working plans
before they had a record here; each names its source document and the date of the ruling.

The numbering has gaps: the records wholly about a client this repository no longer holds (the compute and Ray plane,
the runners, the media plane, the annotator's labeling, the micro-frontend zones and their backend-for-frontend) were
removed with those clients. Each is in git history at `64ef118a9`, the last commit that holds every client, and moves
with its client to that client's own repository.

Each record carries a `**Status:**` line near its top, which the Status column repeats: **accepted** means it still describes how
the lakehouse works (**amended** when a later record changed part of it), **superseded by NNNN** means that later record
replaced the decision, and **retired** means what it decided about is gone from the lakehouse with no single record
replacing it; a superseded or retired record is kept as written, as the record of the decision.

| ADR | Label | Decision | Status |
| --- | --- | --- | --- |
| [0001](0001-p0-1-why-e2e-stack-sh-exists-live-verify-honesty.md) | P0.1 | why e2e_stack.sh exists (live-verify honesty) | accepted |
| [0002](0002-p0-2-claim-lint-the-grep-provable-invariants.md) | P0.2 | claim-lint (the grep-provable invariants) | accepted |
| [0003](0003-p1-1-outbox-observability-the-four-signals.md) | P1.1 | outbox observability (the four signals) | accepted |
| [0004](0004-p1-2-bounded-oldest-first-outbox-drain.md) | P1.2 | bounded, oldest-first outbox drain | accepted |
| [0005](0005-p2-1-single-base-cascade-write.md) | P2.1 | single-base cascade write | retired |
| [0006](0006-16-dapr-workflow-for-silver-to-gold-promotion.md) | #16 | Dapr Workflow for silver-to-gold promotion (superseded by 0154) | superseded by 0154 |
| [0007](0007-7a-live-verification-residuals.md) | §7a | live-verification residuals | retired |
| [0008](0008-9-feature-gaps-the-open-backlog.md) | §9 | feature gaps (the open backlog) | retired |
| [0009](0009-12-prod-hardening-backlog-native-switches-off.md) | §12 | prod-hardening backlog (native switches off) | retired |
| [0011](0011-blob-pointer-lifecycle-gc-never-collect-referenced-artifacts.md) |  | blob-pointer-lifecycle GC — never collect referenced artifacts | retired |
| [0012](0012-schema-declaration-claim-check-hardening.md) |  | schema-declaration + claim-check hardening | retired |
| [0013](0013-age-on-cnpg-vs-lance-native-graph-the-lineage-store-decision.md) |  | AGE-on-CNPG vs Lance-native-graph (the lineage-store decision) | superseded by 0158 |
| [0014](0014-control-plane-vs-data-plane-split-the-prod-cut.md) |  | Control-plane vs data-plane split (the prod cut) | accepted |
| [0015](0015-3-a-per-warehouse-bucket-physical-multi-tenancy.md) | #3-A | per-warehouse bucket (physical multi-tenancy) | amended |
| [0016](0016-3-b-lance-multi-base-throughput-tiering-dr.md) | #3-B | Lance multi-base (throughput, tiering, DR) | accepted |
| [0017](0017-38b-mv-lineage-is-wontfix-no-source-tables.md) | #38b | MV-lineage is WONTFIX (no source_tables) | accepted |
| [0018](0018-lance-spec-landmines.md) |  | Lance-spec landmines | accepted |
| [0019](0019-feature-gap-1-serving-blob-serving-is-a-governed-proxy-not.md) |  | FEATURE-GAP §1 (serving) — blob serving is a governed proxy, not presigned URLs | accepted |
| [0020](0020-feature-gap-minor-deviations-1-7-the-spec-deviation-register.md) |  | FEATURE-GAP minor deviations #1–#7 — the spec-deviation register | accepted |
| [0021](0021-gateway-checks-where-auth-lives-2026-07-23.md) |  | Gateway checks — where auth lives (2026-07-23) | amended |
| [0022](0022-ui-operability-boundaries-what-deliberately-has-no-browser.md) |  | UI-operability boundaries — what deliberately has NO browser surface (2026-07-23) | retired |
| [0023](0023-workflow-history-has-no-browser-surface-the-alert-is-the.md) |  | Workflow history has no browser surface — the ALERT is the surface (2026-08-26, owner ruling) | retired |
| [0024](0024-team-role-administration-wontfix-until-the-keycloak-sync.md) |  | Team/role administration — WONTFIX until the Keycloak sync (2026-07-23) | retired |
| [0026](0026-catalog-control-wildcard-masking-accepted-at-replicas-1.md) |  | CATALOG_CONTROL wildcard masking — accepted at replicas:1 (2026-07-23) | retired |
| [0027](0027-control-events-broadcast-ring-buffer.md) |  | control-events — broadcast + ring buffer (reopened by 0199, amended 2026-11-14, XC-199) | superseded |
| [0028](0028-control-events-per-replica-cursor-boundary.md) |  | control-events — per-replica cursor boundary (reopened by 0199) | superseded |
| [0029](0029-control-events-estate-admin-scope.md) |  | control-events — estate-admin scope | accepted |
| [0031](0031-control-events-fail-open-emit-contract.md) |  | control-events — fail-open emit contract | amended |
| [0032](0032-p3b-alerting-rule-logic-proven-hermetically-the-live.md) | P3b | alerting: rule logic proven hermetically; the live transport is a drill | amended |
| [0033](0033-p4-p7-backups-structural-spofs-the-prod-answer-is.md) | P4/P7 | backups + structural SPOFs: the prod answer is externalize, not in-chart HA | amended |
| [0034](0034-medallion-tiers-hybrid-physical-layout-2026-07-24.md) |  | Medallion tiers — hybrid physical layout (2026-07-24) | superseded by 0155 |
| [0036](0036-ingest-orchestration-dapr-workflow-is-adopted-the-estate-is.md) |  | Ingest orchestration — Dapr Workflow IS adopted; the estate is event-driven now (2026-08-03, owner ruling) (superseded by 0154) | superseded by 0154 |
| [0037](0037-the-outbox-is-application-side-and-dapr-s-transactional.md) |  | The outbox is application-side, and Dapr's transactional outbox cannot replace it (2026-08-15) | accepted |
| [0038](0038-helm-release-storage-the-sql-driver-stands-the-chart-is-not.md) |  | Helm release storage: the SQL driver stands; the chart is NOT split (2026-08-15) | amended |
| [0039](0039-lineage-records-what-happened-to-data-an-authorization.md) |  | Lineage records what happened to DATA; an authorization denial is not a data event (2026-08-16) | accepted |
| [0040](0040-the-publication-verdict-rides-the-run-facet-not-the-inbox.md) |  | The publication verdict rides the run FACET, not the inbox pointer (2026-08-16) | retired |
| [0041](0041-watch-enrolment-does-not-wait-for-the-platform-rask-io-crd.md) |  | Watch enrolment does not wait for the `platform.rask.io` CRD (2026-08-16) | retired |
| [0043](0043-the-bell-cannot-carry-the-publication-verdict-and-the.md) |  | The bell cannot carry the publication verdict, and the reason is the claim check (2026-08-16) | retired |
| [0044](0044-comments-carry-rationale-and-provenance-never-a-changelog.md) |  | Comments carry rationale and provenance, never a changelog of the prose (2026-08-30, owner ruling) | accepted |
| [0045](0045-the-lakehouse-cloud-native-cutover-2026-09-03-04.md) |  | The lakehouse cloud-native cutover (2026-09-03/04) (superseded in part by 0198) | amended |
| [0046](0046-a-rename-moves-a-pointer-not-bytes-2026-09-04.md) |  | A rename moves a POINTER, not bytes (2026-09-04) | accepted |
| [0047](0047-the-python-estate-audit-2026-08-07-2026-09-05.md) |  | The Python estate audit (2026-08-07 → 2026-09-05) | accepted |
| [0048](0048-a-repeating-condition-is-a-level-not-an-event-2026-08-30.md) |  | A repeating condition is a LEVEL, not an event (2026-08-30) | accepted |
| [0049](0049-maintenance-leaves-the-planner-pod-2026-09-04.md) |  | Maintenance leaves the planner pod (2026-09-04) (superseded in part by 0198) | superseded by 0162 |
| [0050](0050-is-this-governed-at-all-is-a-question-openfga-answers-in.md) |  | "Is this governed at all" is a question OpenFGA answers in one pass (2026-09-11) | accepted |
| [0051](0051-cascade-repair-detection-and-the-repair-verb-2026-09-04.md) |  | Cascade repair — detection, and the repair verb (2026-09-04) | retired |
| [0052](0052-the-compute-plane-is-decoupled-a-port-two-adapters-and-no.md) |  | The compute plane is decoupled: a port, two adapters, and no engine in the platform (2026-09-04) | superseded by 0155 |
| [0053](0053-a-stage-runner-runs-a-stage-nothing-was-ever-moved-2026-09.md) |  | A stage runner runs a stage; nothing was ever moved (2026-09-07) | retired |
| [0054](0054-on-a-drifted-estate-omitting-a-value-is-not-a-no-op-2026-09.md) |  | On a drifted estate, omitting a value is not a no-op (2026-09-07) | accepted |
| [0055](0055-a-privileged-credential-has-three-halves-2026-09-07.md) |  | A privileged credential has THREE halves (2026-09-07) | superseded by 0083 |
| [0056](0056-a-control-s-name-is-not-evidence-that-it-exists-2026-09-07.md) |  | A control's NAME is not evidence that it exists (2026-09-07) | accepted |
| [0057](0057-a-dependency-revert-that-leaves-the-range-open-reverts.md) |  | A dependency revert that leaves the range open reverts nothing (2026-09-07) | accepted |
| [0058](0058-a-dedicated-credential-is-a-property-of-the-transport-not.md) |  | A dedicated credential is a property of the TRANSPORT, not only of the service (2026-09-07) | accepted |
| [0059](0059-counting-one-plane-and-calling-it-the-estate-2026-09-07.md) |  | Counting one plane and calling it the estate (2026-09-07) | accepted |
| [0060](0060-an-operator-toggle-is-not-evidence-the-resource-exists-2026.md) |  | An operator toggle is not evidence the resource exists (2026-09-07) | accepted |
| [0061](0061-do-not-add-a-control-before-its-verifier-2026-09-07.md) |  | Do not add a control before its verifier (2026-09-07) | accepted |
| [0062](0062-bounding-a-read-changes-what-every-caller-of-the-unbounded.md) |  | Bounding a read changes what every caller of the unbounded contract MEANS (2026-09-07) | accepted |
| [0063](0063-the-object-store-is-minio-and-the-reason-is-who-may-call.md) |  | The object store is MinIO, and the reason is who may call AssumeRole (2026-09-11, LH-133) (superseded by 0168) | superseded by 0168 |
| [0065](0065-result-is-a-capability-and-both-stage-lanes-go-through-the.md) |  | `RESULT` is a capability, and both stage lanes go through the port (2026-09-17) | retired |
| [0066](0066-four-rulings-on-the-lakehouse-s-unblocked-rows-owner-2026.md) |  | Four rulings on the lakehouse's unblocked rows (owner, 2026-09-19) (first ruling superseded by 0238) | amended |
| [0067](0067-the-three-mesh-headers-stay-in-the-spec-document-and-the.md) |  | The three mesh headers stay in the spec document, and the quota has no upstream precedent (owner, 2026-09-20) | amended |
| [0068](0068-the-r-rulings-are-the-lance-ns-merge-s-they-were-accepted.md) |  | The `R#` rulings are the lance-ns merge's, they were ACCEPTED in July, and three rows gated on them anyway (2026-09-20) | retired |
| [0070](0070-four-owner-answers-and-the-reference-implementation-that.md) |  | Four owner answers, and the reference implementation that unblocked three of them (owner, 2026-09-21) | accepted |
| [0071](0071-compaction-mode-is-not-a-measure-of-where-bytes-moved-2026.md) |  | `compaction_mode` is not a measure of where bytes moved (2026-09-21) | retired |
| [0072](0072-a-resource-measurement-runs-outside-the-thing-it-measures.md) |  | A resource measurement runs OUTSIDE the thing it measures (2026-09-21) | accepted |
| [0073](0073-a-memory-bound-applies-at-every-hop-not-at-the-layer-that.md) |  | A memory bound applies at every hop, not at the layer that happens to set it (2026-09-22) | accepted |
| [0074](0074-a-duration-is-not-evidence-of-the-mechanism-that-produced.md) |  | A duration is not evidence of the mechanism that produced it (2026-09-22) | accepted |
| [0075](0075-a-producer-signs-for-a-person-by-declaring-it-lh-064-owner.md) |  | A producer signs for a person by DECLARING it (LH-064, owner 2026-09-24) (superseded by the Ed25519 signing entry of 2026-10-02) | superseded by 0084 |
| [0076](0076-code-with-no-production-caller-is-deleted-with-the-tests.md) |  | Code with no production caller is deleted with the tests that kept it green (owner, 2026-09-25) | accepted |
| [0077](0077-a-producer-door-on-an-existing-resource-authorizes-on-that.md) |  | A producer door on an existing resource authorizes on THAT resource (owner, 2026-09-25) | retired |
| [0078](0078-get-stage-runners-admits-any-signed-in-caller-owner-default.md) |  | `GET /stage-runners` admits any signed-in caller (owner default, 2026-09-26) | retired |
| [0079](0079-2026-09-26-phase-1-s-five-criteria-and-the-backlog-does-not.md) |  | 2026-09-26 — Phase 1's five criteria, and the backlog does not grow without the owner | accepted |
| [0080](0080-lineage-s-bus-consumer-is-durable-and-a-graph-rebuild-is-an.md) |  | Lineage's bus consumer is durable, and a graph rebuild is an explicit step (LH-303, owner 2026-09-26) (amended 2026-11-14, XC-199) | amended |
| [0081](0081-dropped-at-means-no-longer-catalogued-at-this-id-lh-144.md) |  | `dropped_at` means "no longer catalogued at this id" (LH-144, owner scope 2026-09-27) | superseded by 0158 |
| [0082](0082-the-store-s-newest-authorization-model-decides-nothing-each.md) |  | The store's newest authorization model decides nothing; each component uses the model its image carries (LH-201, 2026-09-28) | accepted |
| [0083](0083-a-service-is-the-serviceaccount-its-projected-token-names.md) |  | A service is the ServiceAccount its projected token names (LH-220, D1, 2026-10-02) (amended 2026-11-16: a door bounds a token's minted lifetime) | accepted |
| [0084](0084-lineage-events-are-signed-with-ed25519-the-keys-in-the.md) |  | Lineage events are signed with Ed25519, the keys in the store (LH-064, owner 2026-10-02) | amended |
| [0085](0085-the-bus-doors-verify-lh-064-s-signatures-before-they-act-xc.md) |  | The bus doors verify LH-064's signatures before they act (XC-078 slice 1, owner 2026-10-04) (amended 2026-11-14, XC-199) | amended |
| [0086](0086-nats-authenticates-every-client-one-user-per-app-xc-078.md) |  | NATS authenticates every client, one user per app (XC-078 slices 2 and 3, owner 2026-10-04/05) (amended 2026-11-14, XC-199, superseded in its credential mechanism by 0207) | amended |
| [0087](0087-the-notifications-reconciler-reads-the-whole-run-feed.md) |  | The notifications reconciler reads the whole run feed through a rung of its own (CTL-021, 2026-10-05) | retired |
| [0088](0088-a-ray-stage-run-is-a-plan-closed-by-its-job-s-report-or-the.md) |  | A Ray stage run is a plan, closed by its job's report or the sweep (CP-029 S1, 2026-10-05) | retired |
| [0089](0089-a-warehouse-in-another-object-store-is-refused-until-its.md) |  | A warehouse in another object store is refused until its credential is consumed (LH-205, 2026-10-05) | accepted |
| [0090](0090-the-client-direct-commit-holds-each-fragment-to-its-data.md) |  | The client-direct commit holds each fragment to its data files (LH-211, 2026-10-05) | amended |
| [0091](0091-the-promotion-review-goes-through-the-saga-port-lh-226-2026.md) |  | The promotion review goes through the saga port (LH-226, 2026-10-05) | superseded by 0154 |
| [0092](0092-restore-serves-its-branch-and-the-branch-gate-drives-the.md) |  | restore serves its branch, and the branch gate drives the doors (LH-272, 2026-10-05) | accepted |
| [0093](0093-a-writer-cannot-rewrite-a-table-s-provenance-lh-208-2026-10.md) |  | A writer cannot rewrite a table's provenance (LH-208, 2026-10-05) | accepted |
| [0094](0094-an-external-blob-base-is-authorized-per-table-and-per.md) |  | An external blob base is authorized per table and per object, and no vend grants one (LH-209, 2026-10-05) | accepted |
| [0095](0095-a-branch-s-directory-holds-only-that-branch-s-files-lh-203.md) |  | A branch's directory holds only that branch's files (LH-203, 2026-10-05) | accepted |
| [0096](0096-a-write-event-names-the-commit-the-write-made-version-ref.md) |  | A write event names the commit the write made: version, ref and branch incarnation (LH-214, 2026-10-05) | accepted |
| [0097](0097-one-dataset-location-has-one-holder-and-the-purge-spares.md) |  | One dataset location has one holder, and the purge spares bytes any id resolves to (LH-204, 2026-10-05) | accepted |
| [0098](0098-a-namespace-overwrite-replaces-only-an-empty-namespace-and.md) |  | A namespace Overwrite replaces only an empty namespace, and a Skip drop finishes the trailer (LH-037, 2026-10-05) | accepted |
| [0099](0099-an-overwrite-is-a-new-version-of-the-same-table-lh-242-2026.md) |  | An Overwrite is a new version of the same table (LH-242, 2026-10-05) | accepted |
| [0100](0100-an-erasure-is-verified-on-bytes-index-segments-held.md) |  | An erasure is verified on bytes: index segments, held surfaces and the branch copy cap (LH-263, 2026-10-05) | amended |
| [0101](0101-a-stage-re-run-writes-what-its-upstream-holds-now-and-adds.md) |  | A stage re-run writes what its upstream holds now, and adds a column by `id` (LH-213, 2026-10-05) | retired |
| [0102](0102-the-sweep-is-the-one-reclaimer-lance-s-commit-path-auto.md) |  | The sweep is the one reclaimer: Lance's commit-path auto-cleanup is closed (LH-245, 2026-10-05) | accepted |
| [0103](0103-every-committing-door-disarms-the-ref-first-the-sweep-is.md) |  | Every committing door disarms the ref first; the sweep is the backstop (LH-245, 2026-10-05) | accepted |
| [0104](0104-a-carried-blob-column-keeps-every-payload-and-its-field.md) |  | A carried blob column keeps every payload and its field metadata (LH-217, 2026-10-05) | retired |
| [0105](0105-a-training-run-is-a-work-order-and-only-an-engine-that-can.md) |  | A training run is a work order, and only an engine that can lose a record is resubmitted to (CP-044, 2026-10-05) | retired |
| [0106](0106-the-stage-write-is-one-module-both-engines-land-through-cp.md) |  | The stage write is one module both engines land through (CP-056 step 2, 2026-10-05) | retired |
| [0107](0107-keep-the-catalog-diy-not-lakekeeper-gravitino-unity-or-ducklake.md) |  | Keep the catalog DIY, not Lakekeeper, Gravitino, Unity or DuckLake (2026-09-02) | accepted |
| [0108](0108-the-lance-ns-merge-is-total-and-the-medallion-replaces-rask-s.md) | R1, R2 | The lance-ns merge is total, and the medallion replaces rask's orchestration (R1, R2, 2026-07-24) | superseded by 0154 |
| [0110](0110-serialization-is-a-projection-from-gold-served-by-its-own.md) | R4, R25 | Serialization is a projection from gold, served by its own service (R4, R25, 2026-07-24) | retired |
| [0111](0111-gold-carries-its-lineage-as-a-jsonb-column-r26-2026-07-28.md) | R26 | Gold carries its lineage as a JSONB column (R26, 2026-07-28) | superseded by 0156 |
| [0114](0114-lance-ns-s-frontend-toolchain-and-zone-directory-win-r10-r11.md) | R10, R11 | lance-ns's frontend toolchain and zone directory win (R10, R11, 2026-07-27) | amended |
| [0115](0115-dagger-tracks-the-newest-release-r12-2026-07-27.md) | R12 | Dagger tracks the newest release (R12, 2026-07-27) | accepted |
| [0116](0116-the-otel-collector-is-the-only-log-shipper-r13-2026-07-27.md) | R13 | The OTel Collector is the only log shipper (R13, 2026-07-27) | amended |
| [0117](0117-nginx-is-retired-and-the-fastapi-gateway-is-the-in-cluster.md) | merge decision 4, R14 | nginx is retired, and the FastAPI gateway is the in-cluster edge (merge decision 4, R14, 2026-07-24) (the gateway is removed by 0165) | superseded by 0165 |
| [0118](0118-common-merges-into-service-kit-r19-2026-07-27.md) | R19 | common merges into service-kit (R19, 2026-07-27) | superseded by 0195 |
| [0120](0120-one-compute-lineage-layer-lineage-kit-r21-2026-07-27.md) | R21 | One compute-lineage layer, `lineage-kit` (R21, 2026-07-27) | superseded by 0195 |
| [0121](0121-raw-is-not-a-catalog-tier-and-ingest-is-its-own-service-r23.md) | R23, R24 | Raw is not a catalog tier, and ingest is its own service (R23, R24, 2026-07-28) (R24 superseded by 0154) | superseded by 0154 |
| [0123](0123-storage-is-registered-with-a-role-r28-2026-07-28.md) | R28 | Storage is registered with a role (R28, 2026-07-28) | superseded by 0210 |
| [0124](0124-chart-unification-one-control-plane-each-one-object-store.md) | P4 | Chart unification: one control plane each, one object store, every hook pod labelled (P4, 2026-07-24) | amended |
| [0125](0125-age-on-cnpg-via-imagevolume-behind-its-own-gate-merge.md) | merge decision 1 | AGE on CNPG via ImageVolume, behind its own gate (merge decision 1, 2026-07-24) | amended |
| [0126](0126-the-merge-s-other-four-decisions-dex-stays-zone-names-stay.md) | merge decisions 2–5 | The merge's other four decisions: Dex stays, zone names stay, e2e is extended, NATS HA is parked (2026-07-24) | amended |
| [0127](0127-an-existing-lance-table-enters-by-fragment-append-or-the.md) | ingest 1b | An existing Lance table enters by fragment append or the register door, never by overwrite (ingest 1b, 2026-08-07) | amended |
| [0128](0128-incremental-ingest-is-an-anti-join-against-bronze-on-a-cron.md) | ingest 1c | Incremental ingest is an anti-join against bronze, on a cron (ingest 1c, 2026-08-07) | superseded by 0154 |
| [0129](0129-ingest-needs-the-warehouse-and-namespace-never-the-table.md) | ingest 1d | Ingest needs the warehouse and namespace, never the table (ingest 1d, 2026-08-07) | superseded by 0154 |
| [0130](0130-a-manual-push-to-bronze-is-an-authorization-policy-not-a.md) | ingest 2 | A manual push to bronze is an authorization policy, not a tier guard (ingest 2, 2026-08-07) | superseded by 0211 |
| [0131](0131-annotations-are-derived-and-readiness-is-the-published-tag.md) | ingest 3/4 | Annotations are derived, and readiness is the `published` tag (ingest 3/4, 2026-08-07) | amended |
| [0132](0132-the-two-cascade-heads-are-distinct-events-and-both-fire.md) | §10 | The two cascade heads are distinct events, and both fire (2026-08-15) | retired |
| [0133](0133-a-synchronous-head-s-trigger-rides-the-caller-retry-contract.md) | §11 | A synchronous head's trigger rides the caller-retry contract (2026-08-15) | retired |
| [0134](0134-the-stage-workflow-review-and-its-operator-surface-superseded.md) | §12 | The stage workflow review and its operator surface (2026-08-16, superseded by 0088) | retired |
| [0138](0138-an-erasure-rebases-a-pinning-branch-after-a-seven-day-notice.md) | D4 | An erasure releases a pinning branch or tag after a seven-day notice (2026-10-10) | amended |
| [0139](0139-training-stays-in-the-producer-and-names-no-engine.md) | CP-044 | Training stays in the lakehouse producer and names no engine (2026-10-10) (superseded by 0155) | superseded by 0155 |
| [0141](0141-the-orphan-scan-reports-and-does-not-gate-the-purge.md) | D13 | The orphan scan reports and does not gate the purge (2026-10-10) | accepted |
| [0142](0142-no-observability-backend-receives-the-object-store-root-key.md) | LH-161 | No observability backend receives the object store's root key (2026-10-10) | accepted |
| [0143](0143-a-project-is-created-by-an-estate-admin-or-an-operator.md) | D2 | A project is created by an estate admin or an operator (2026-10-10) | accepted |
| [0144](0144-storage-credentials-are-vended-to-any-authenticated-client.md) | D9 | Storage credentials are vended to any authenticated client, wherever it runs (2026-10-10) | accepted |
| [0145](0145-the-unused-project-admin-relations-are-deleted.md) | CTL-019 | The unused project admin relations are deleted (2026-10-10) | accepted |
| [0146](0146-an-expired-drop-releases-its-grants-and-its-name.md) | LH-228 | An expired drop releases its grants and its name (2026-10-10) | accepted |
| [0147](0147-produce-asks-the-catalog-where-bronze-lives.md) | D6 | /produce asks the catalog where bronze lives (2026-10-10) | retired |
| [0148](0148-classification-governs-delivery-not-column-reads.md) | LH-288 | Classification governs delivery, not column reads (2026-10-10) | accepted |
| [0149](0149-one-token-grammar-for-every-door.md) | LH-300 | One token grammar for every door (2026-10-10) | accepted |
| [0150](0150-protection-guards-deletion-not-history-reclaim.md) | LH-300 | Protection guards deletion, not history reclaim (2026-10-10) | accepted |
| [0151](0151-a-boot-bound-secret-rotates-only-for-consumers-rask-owns.md) | D8 | A boot-bound secret rotates only for consumers rask owns in production (2026-10-10) | amended |
| [0152](0152-service-kit-ships-py-typed-and-skips-report-zeros.md) | PS | service-kit ships py.typed, and skip attribution reports zeros (2026-10-10) | superseded by 0195 |
| [0153](0153-the-app-chart-is-the-product.md) | XC-085 | The app chart is the product; operators, compute and observability are prerequisites (2026-10-11) (reopened by 0199) | amended |
| [0154](0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md) | LH-461 | The lakehouse runs no ingest and no workflow engine; data enters through the catalog's namespace doors (2026-10-12) | accepted |
| [0155](0155-the-medallion-is-tier-governance-in-the-catalog.md) | LH-461 | The medallion is tier governance inside the catalog; the lakehouse runs no stage, no training and no engine (2026-10-12) | amended |
| [0156](0156-the-audit-grilling-amends-0155.md) | LH-464 | The lakehouse audit's grilling amends ADR 0155: a tag gate, provenance in the spec Context, and one tier judge (2026-10-12) | amended |
| [0157](0157-stock-clients-commit-through-managed-versioning.md) | C3 | Stock clients commit through managed versioning; pylance 13 now; the controlplane is deleted (2026-10-12) | accepted |
| [0158](0158-provenance-is-a-service-the-lineage-graph-is-bring-your-own.md) | LH-468 | Provenance is a rask service; the lineage graph is bring-your-own (2026-10-12) | accepted |
| [0159](0159-four-owner-rulings-recorded-from-agent-memory.md) | LH-063 | Four owner rulings of 2026-09-25/26 that no ADR recorded: branch writes, the principal key, catalog drop events, an unplannable compaction (2026-10-12) | amended |
| [0160](0160-the-tier-judge-owns-the-write-rung-and-a-tier-is-declared-once.md) | LH-470 | The tier judge owns the write rung, and a tier is declared once (2026-10-13) | superseded by 0211 |
| [0161](0161-the-tag-gate-runs-at-publish.md) | LH-466 | The tag gate runs when a version is published, so a hold is the publish door's answer (2026-10-15) | superseded by 0212 |
| [0162](0162-the-lakehouse-builds-nothing-maintenance-decides.md) | LH-467 | The lakehouse builds nothing: compaction and indexing commit through `version/create`, and maintenance decides (2026-10-15) (superseded in part by 0198) | amended |
| [0163](0163-an-erasure-is-an-obligation-a-job-fulfils-and-the-catalog-verifies.md) | LH-493 | An erasure is an obligation a bring-your-own job fulfils and the catalog verifies (2026-10-15) | amended |
| [0164](0164-a-stock-client-commits-on-a-branch-through-create-table-version.md) | LH-490 | A stock client commits on a branch through `CreateTableVersion`; `CreateTableBranch` creates it (2026-10-15) | accepted |
| [0165](0165-the-edge-is-the-platforms-gateway-api.md) | XC-150 | The edge is the platform's Gateway: HTTPRoutes with a prefix rewrite, one `RASK_EDGE_URL`, Traefik's Gateway provider in development (2026-10-16) | accepted |
| [0166](0166-a-secret-read-from-the-store-is-re-read-on-a-ttl.md) | XC-082 | A secret read from the store is re-read on a TTL; a service's own S3 key pair is held in the store (2026-10-16) (reopened by 0199, amended by 0207) | amended |
| [0167](0167-the-deployed-estate-is-driven-per-deploy-not-on-a-clock.md) | XC-033 | The deployed estate is driven per deploy, not on a clock; the e2e lane runs every module it can serve (2026-10-18) | accepted |
| [0168](0168-the-development-object-store-is-rustfs.md) | XC-163 | The development and CI object store is RustFS; MinIO leaves the repo (2026-10-18) (superseded in part by 0196) | amended |
| [0169](0169-each-app-reads-only-its-own-secrets-every-sidecar-logs-in-as-itself.md) | XC-165 | Each app reads only its own secrets: every sidecar logs in to the store as its own ServiceAccount (2026-10-18) (amended 2026-11-14, XC-199) | amended |
| [0170](0170-the-catalogs-store-identity-is-its-serviceaccount.md) | XC-083 | The catalog's store identity is its ServiceAccount: its own IO and every vend are sessions its token is exchanged for (2026-10-18) (amended 2026-11-14, XC-199) | amended |
| [0171](0171-the-lakehouse-knows-no-annotation-tool.md) | XC-167 | The lakehouse knows no annotation tool: rask's annotator is a client with its own release, state and roles (2026-10-18) | accepted |
| [0172](0172-a-location-claims-release-replaces-the-claim-it-read.md) | LH-458 | A location claim's release replaces the claim it read, and nothing deletes a `_locations/` record (2026-10-19) | accepted |
| [0173](0173-tables-and-namespaces-are-keyed-by-a-minted-uuid.md) | LH-512 | Every table and namespace is keyed by a uuid the catalog mints; no name reaches a storage path, a credential's policy or an FGA object (2026-10-21) | accepted |
| [0174](0174-the-provenance-namespace-is-maintained-as-every-table-is.md) | LH-529 | The provenance namespace is maintained as every table is: a declared retention, a bring-your-own compaction job, and expiry after each compaction (2026-10-23) | amended |
| [0175](0175-a-data-base-is-its-tables-storage.md) | LH-286 | A data base is its tables' storage: reached under the catalog's own identity, and reclaimed by maintenance (2026-10-24) | accepted |
| [0176](0176-a-tables-history-is-fenced-between-reclaims-and-ref-writes.md) | LH-308 | A table's history is fenced between reclaims and ref writes (2026-10-24) | amended |
| [0177](0177-the-commit-is-the-outbox.md) | LH-497 | The commit is the outbox: every version names its author, and a lost announcement is made from the version log (2026-10-25) | accepted |
| [0178](0178-an-erasure-is-held-until-every-table-derived-from-it-has-an-obligation.md) | LH-332 | An erasure is held until every table derived from its table has an obligation of its own (2026-10-26) | accepted |
| [0179](0179-branch-creates-take-turns-and-leases-run-on-the-stores-clock.md) | LH-413 | Branch creates take turns, leases run on the store's clock, and edges name a branch's incarnation (2026-10-26) | accepted |
| [0180](0180-no-lakehouse-run-carries-a-nominal-time.md) | LIN-002 | No lakehouse run carries a nominal time (2026-10-27) | accepted |
| [0181](0181-a-dex-client-signed-in-for-itself-is-a-machine-principal.md) | XC-174 | A Dex client signed in for itself is a machine principal (2026-10-27) | amended |
| [0182](0182-each-catalog-replica-hears-the-control-broadcast-through-a-durable-of-its-own.md) | LH-305 | Each catalog replica hears the control broadcast through a durable of its own (2026-10-27) (superseded in its mechanism 2026-11-14, XC-199) | amended |
| [0183](0183-an-erasure-names-every-table-a-run-declared-it-read-whatever-lineage-has-recorded.md) | LH-541 | An erasure names every table a run declared it read, whatever lineage has recorded (2026-10-28) | accepted |
| [0184](0184-a-committed-file-overwritten-in-place-is-found-by-the-sweep.md) | LH-419 | A committed file overwritten in place is found by the sweep (2026-10-30) | accepted |
| [0185](0185-the-catalog-reclaims-each-roots-namespace-index-and-holds-no-connection-past-it.md) | LH-251 | The catalog reclaims each root's namespace index, and holds no connection past it (2026-10-30) (reopened by 0199) | accepted |
| [0186](0186-a-commit-that-lost-its-race-takes-its-refs-turn.md) | LH-259 | A commit that lost its race takes its ref's turn (2026-10-31) | accepted |
| [0187](0187-a-re-announcement-is-signed-only-for-the-author-the-catalog-recorded.md) | LH-550 | A re-announcement is signed only for the author the catalog recorded authorizing the commit (2026-11-01) | accepted |
| [0188](0188-a-lost-publication-is-announced-from-its-tag-and-lifecycle-markers-stay-best-effort.md) | LH-552 | A lost publication is announced from its tag; a table's lifecycle markers stay best-effort (2026-11-01) (reopened by 0199, amended by 0205) | amended |
| [0189](0189-the-product-chart-carries-no-engine-seam.md) | XC-182 | The product chart carries no engine seam: a bring-your-own engine is a client like any other (2026-11-01) | amended |
| [0190](0190-the-notifications-inbox-is-a-client-of-the-lakehouses-events.md) | XC-188 | The notifications inbox is a client of the lakehouse's events: the lakehouse emits, a notifier delivers (2026-11-02; the inbox retired by 0193; amended 2026-11-14, XC-199) | amended |
| [0191](0191-a-rename-is-one-renamed-dataset-and-a-commit-names-its-writers-run-as-parent.md) | LH-554 | A rename is one renamed dataset, and a commit names its writer's run as its parent (2026-11-03) | accepted |
| [0192](0192-a-services-roles-are-granted-at-the-catalogs-doors-scoped-to-the-tenants-it-serves.md) | LH-563 | A service's roles are granted at the catalog's doors, scoped to the tenants it serves (2026-11-06) (reopened by 0199, amended by 0206) | amended |
| [0193](0193-the-inbox-is-retired-and-the-console-joins-the-product.md) | XC-195 | The inbox is retired, and the console joins the product: the bell is a browser-side log of the reader's own writes (2026-11-06) (amended 2026-11-14, XC-199) | accepted |
| [0194](0194-the-dev-estates-release-values-are-composed-from-git-alone.md) | XC-194 | The dev estate's release values are composed from git alone: no live values read back, and the schema refuses an undeclared key (2026-11-07) | accepted |
| [0195](0195-the-three-kits-fold-into-one-lakehouse-library.md) | owner | The three kits fold into one lakehouse library: one package by module, no extras, no audience contracts, nothing a client imports (2026-11-07) (reopened by 0199) | accepted |
| [0196](0196-an-install-from-git-converges-under-argo-cd.md) | XC-164 | An install from git converges under Argo CD, and a changed input converges on the next sync (2026-11-07) (reopened by 0199, amended 2026-11-14, XC-199) | accepted |
| [0197](0197-maintenance-writes-only-under-a-vend-and-no-workload-holds-a-store-key.md) | XC-084, LH-219, LH-238 | Maintenance writes only under a vend, and no workload holds a store key (2026-11-08) (amended by 0204) | amended |
| [0198](0198-maintenance-is-driven-by-commits-and-a-clone-keeps-its-source-by-a-tag.md) | owner | Maintenance is driven by commits, and a clone keeps its source by a tag (2026-11-08) (reopened by 0199, amended 2026-11-14, XC-199, amended by 0207 and 0238) | amended |
| [0199](0199-nats-is-the-one-bus-and-the-design-review-reopens-eight-decisions.md) | owner | NATS is the one bus, the library takes subpackages, and the design review reopens eight decisions (2026-11-09) (amended by 0206, and 2026-11-14, XC-199, track D closed by 0207, decision 3 amended by 0224) | accepted |
| [0200](0200-the-workbench-dock-is-horizon-layout.md) | owner | The workbench's dock is horizon-layout: dockview 8 moved keyboard control into a separately licensed package (2026-11-11) | accepted |
| [0201](0201-the-console-holds-its-api-client-and-graph-views.md) | owner | The console holds its API client and graph views; `@rask/ui` is the one package, read from source (2026-11-11) | accepted, superseded in part by 0223 |
| [0202](0202-the-console-has-one-navigation-and-filters-by-project-in-the-url.md) | owner | The console has one navigation, the sidebar, and filters its lists by project in the URL in place of an active project (2026-11-11) | amended |
| [0203](0203-a-lakehouse-process-tells-the-truth-about-itself.md) | owner | A lakehouse process tells the truth about itself: supervised loops end the process, readiness answers from memory and gates on what a door needs, the caller is judged before its body, and a request past its deadline is answered while its door runs on (2026-11-12) | accepted |
| [0204](0204-maintenances-commits-are-the-catalogs-and-its-vend-puts-nothing.md) | LH-575 | Maintenance's commits are the catalog's, at maintainer doors, and its vend gets and deletes and puts nothing of a table (2026-11-12) (amended by 0238) | amended |
| [0205](0205-a-changes-announcements-are-filed-before-it-and-a-failed-doors-are-finished.md) | LH-576 | A change's announcements are filed before it, and a failed door's are finished by the catalog (2026-11-12) | accepted |
| [0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md) | owner | The tenant stays above the warehouse, names belong to the warehouse, and the catalog converges what git declares; the operator comes later (2026-11-13) | accepted |
| [0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md) | XC-199 | The lakehouse runs no Dapr, and each pod asks the bus for a session with its own token (2026-11-15) | accepted |
| [0208](0208-a-person-is-named-by-their-issuer-and-subject-at-any-openid-provider.md) | XC-214 | A person is named by their issuer and subject at any OpenID provider, several issuers each with idp ids of their own, a client under `<idp id>-client`; a Dex connector map is the one alternative (2026-11-15) | accepted |
| [0209](0209-the-requests-w3c-trace-is-the-one-correlation-id.md) | XC-048 | The request's W3C trace is the one correlation id: request-id is gone, every request runs in a trace, events carry it on their envelope and commits as `rask.traceparent` (2026-11-15) | accepted |
| [0210](0210-the-console-shows-what-is-there-by-its-path.md) | FE-022 | The console shows what is there, by its path: only working pages, Home from real reads, catalog objects named by path, connect snippets, a Versions tab (2026-11-15) | amended |
| [0211](0211-labels-a-project-defines-replace-tiers-and-the-run-rule-stands-alone.md) | LH-596 | Labels a project defines replace tiers, and the run rule stands alone as `rask.requires_run` (2026-11-15) | accepted |
| [0212](0212-publication-goes-and-a-tables-data-contract-is-checked-on-every-commit.md) | LH-594 | Publication goes, and a table's data contract is checked on every commit (2026-11-16) | accepted |
| [0213](0213-a-projects-administrators-are-everyone-its-admin-reaches-through-its-roles.md) | LH-597 | A project's administrators are everyone its admin reaches through its roles (2026-11-16) | accepted |
| [0214](0214-the-e2e-lane-runs-the-telemetry-chain.md) | XC-208 | The e2e lane runs the telemetry chain and reads rask's signals behind the Collector (2026-11-16) | amended |
| [0215](0215-each-service-exports-its-telemetry-to-the-platforms-gateway-as-itself.md) | XC-207 | Each service exports its telemetry to the platform's gateway as itself; the product chart renders no Collector (2026-11-16) | accepted |
| [0216](0216-the-events-poll-reads-the-control-stream.md) | LH-601 | The events poll reads the control stream by sequence, and any catalog replica answers it (2026-11-16) | accepted |
| [0217](0217-four-behaviours-stand-as-the-spec-the-format-and-the-load-leave-them.md) | XC-217 | Four behaviours stand as the spec, the format and the measured load leave them: no inline bytes on the query door, a tag move is last-writer-wins, no query store until listings are interactive, a merge that lost its version is planned again (2026-11-17) | accepted |
| [0218](0218-a-table-carries-no-lance-compaction-config.md) | XC-206 | A table carries no `lance.compaction.*` config: its compaction is planned from its maintenance policy (2026-11-17) | accepted |
| [0219](0219-an-endpoint-module-exports-named-routers-and-a-worker-has-no-api-tree.md) | LH-580 | An endpoint module exports named routers, one list mounts them, and a worker has no api tree (2026-11-18) | accepted |
| [0220](0220-pod-to-pod-transport-encryption-is-the-platforms.md) | LH-580 | Pod-to-pod transport encryption is the platform's; rask serves no TLS between its own pods (2026-11-18) | accepted |
| [0221](0221-protection-guards-a-tables-drop-not-its-rows.md) | XC-219 | Protection guards a table's drop, not its rows: an overwrite, a delete and a merge ask nothing of it (2026-11-20) | accepted |
| [0222](0222-lineage-verifies-wherever-it-can-there-is-no-unenforced-deployment.md) | XC-219 | Lineage verifies wherever it can: the chart has no `signing.enforce`, and lineage refuses to start with auth, a secret store and no signer (2026-11-20) | accepted |
| [0223](0223-the-console-takes-its-design-system-from-the-ui-repository.md) | FE-022 | The console takes its design system from the ui repository: `@ui-kit/core` pinned to a commit, the shell is the console's, `frontend/packages/ui` is gone (2026-11-20) | accepted |
| [0224](0224-the-library-holds-what-two-services-share.md) | LH-578 | The library holds what two services share and imports no service: the twelve single-service modules move into their service, maintenance's classifier of a failed pass stays its own, ADR 0199's ten subpackages are not built, and the library is grouped by job one concern per commit, the service app first, the events second, the auth plane third, the store fourth, the Lance table plane fifth, the catalog's records sixth, the process seventh and the error answers (`problems`) eighth, and the authorization client split by job into six modules (2026-11-20) (the answers group's deferral ended by 0226) | accepted |
| [0225](0225-a-classifier-labels-a-tables-columns-without-holding-its-write-rights.md) | XC-209 | A classifier labels a table's columns without holding its write rights: a governance-only `update_field_metadata` asks `can_classify` in `can_write_data`'s place (2026-11-21) | accepted |
| [0226](0226-every-lakehouse-door-answers-the-specs-error-response.md) | LH-578 | Every lakehouse door answers the spec's ErrorResponse: the domain exception family is deleted, a rask error subclasses the spec class whose code it answers, lineage relays the catalog's code, the issuer mirror answers 503 not 502, and the probes keep their own bodies (2026-11-22) | accepted |
| [0227](0227-a-describer-sees-without-reading-and-a-modifier-runs-the-lifecycle-without-granting.md) | LH-570 | A describer sees without reading, and a modifier runs the lifecycle without granting: the ladder is owner > modifier > writer > reader > describer, both rungs grantable on a project, and the doors that disclose who holds access ask `can_read_assignments` (2026-11-23) | accepted |
| [0228](0228-the-chart-runs-no-postgres.md) | LH-496 | The chart runs no Postgres: OpenFGA's database is the platform's, named by `postgres.externalHost` only while the chart runs OpenFGA; development gets a stock Postgres fixture; the pg_dump job, the AGE image and the CloudNativePG path, fixture and CRDs are gone. Supersedes 0125 |
| [0229](0229-a-deleted-branch-is-hidden-whole-until-its-deadline.md) | LH-429 | Where a warehouse keeps drops for a while a branch delete hides the branch (record, a catalog tag on the cut point, reference file removed) and `branches/restore` brings it back with its commits; the `catalog-branch-trash` timer deletes it at the deadline; an erasure leaves no hidden branch and none is made while one is in flight |
| [0230](0230-the-catalogs-governance-records-live-in-postgres.md) | 2026-11-26 review | Twenty kinds of the catalog's governance record are rows in the platform's Postgres, changed in one transaction a request (psycopg 3, SQLModel, Alembic); names stay in `__manifest`; a table's commit, the six records about it, provenance, OpenFGA and the bus stay; an event owed is a row of the change's transaction; maintenance holds a scoped role; nothing is migrated |
| [0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) | 2026-11-29 grill | The catalog keeps one provenance row per commit and input in its Postgres and answers a table's upstream, downstream and run, judged per table; the commit feed is a catalog door reading the stream by sequence; the lineage service, its intake, forwarder, Lance tables and the Marquez fixture go; a lineage tool is a client's. Supersedes ADR 0158 |
| [0232](0232-a-request-no-door-can-read-is-400-at-every-door.md) | owner, 2026-12-06 | A body or parameter that fails validation is 400 with code 13 at every door, the catalog's own included; no operation declares a 422. Amends ADR 0226 §7. |
| [0233](0233-the-commit-feed-is-the-integration-contract-and-the-bus-stays-internal.md) | owner, 2026-12-07 | The commit feed is the one contract a client integrates against for the lakehouse's events, judged per caller; the bus topics stay internal, the chart declares no bus user for a client, and no per-project subject or pushed stream is built |
| [0234](0234-a-warehouses-byte-quota-is-the-platform-stores-and-a-full-store-is-answered-507.md) | owner, 2026-11-26 and 2026-12-07 | The lakehouse sets and counts no byte quota: a platform caps a warehouse with a hard quota on its bucket, and a write the store refuses at it is answered 507 with code 17, recorded once as `object_store_full` |
| [0235](0235-the-rask-operator-declares-projects-warehouses-roles-and-grants-as-kubernetes-resources.md) | owner, 2026-12-07 | Projects, warehouses, roles and grants (on projects, warehouses and namespaces, to machines and people) are namespaced Kubernetes resources reconciled by a Go operator through the catalog's API with a pod token; the chart keeps only the estate's own grants, a declared object stays `managed_by: git`, data is kept on delete by default, and the tenant part of `catalog.declared` is removed (not yet built, #889) |
| [0237](0237-the-root-listing-narrows-its-warehouses-by-openfgas-whole-list.md) | owner, 2026-12-20 | The root listing narrows its warehouse candidates to OpenFGA's ListObjects for the caller when that list came back before OpenFGA's deadline and under its cap, still checking each warehouse served; one chart value is both deadlines |
| [0238](0238-each-tables-orphan-check-deletes-the-residue-above-its-listing-floor.md) | LH-642 | Each table's orphan check deletes the transaction and deletion files above its listing floor once the store's clock puts them past Lance's grace, under the table's maintain-tier vend; the listing-floor raise is removed (2026-12-20) | accepted |
