# 0211. Labels a project defines replace tiers, and the run rule stands alone (2026-11-15)

**Status:** accepted. Source: owner, 2026-11-15, through the question tool: "Labels you define + a run rule". Row LH-596
(#833). Supersedes [ADR 0160](0160-the-tier-judge-owns-the-write-rung-and-a-tier-is-declared-once.md) and amends
[ADR 0156](0156-the-audit-grilling-amends-0155.md) C8.

## Context

`rask.tier` (`bronze`, `silver` or `gold` on a namespace) was a vocabulary rask invented when the lakehouse ran its own
medallion stages. That vocabulary did two jobs:

- **Classifying.** A namespace said which layer it was.
- **One guarantee.** A write into a declared `silver` or `gold` namespace had to name its run and its inputs.

Neither format nor protocol has tiers:

- Lance's docs use "tier" only for hot/cold storage and the MemWAL (lance `main` a33c4682d).
- lance-namespace keeps free-form `properties` on namespaces and tables (`lance_docs/ns_catalog/spec.yaml`).

So the platform fixed one layering pattern on every user, and tied a real guarantee to it.

The reference answers:

- **Lakekeeper** keeps governance tags. A **definition** belongs to a project and has a name, a scope (the object kinds
  it applies to) and a value kind: a marker, free text, or enumerated with allowed values. An **attachment** applies a
  definition to an object, with a value. The scope and allowed values only grow, the kind never changes, and a
  definition is deleted only once nothing carries it. Its own tests define a tag named `tier` with the value `silver`,
  as a user's choice. Under OpenFGA, tags change no decision.
- **lance-namespace**: properties are a key/value map on the object, written at create.

## Decision

1. **`rask.tier` is deleted.** Removed with it:
   - the judge's tier reading (`TIERS`, `DERIVED_TIERS`);
   - the tier refusals of register, update, add_columns and rename;
   - `can_declare_unowned_tier`;
   - the console's tier badge, filter and Home counts;
   - every test and live suite that declared a tier;
   - `docs/TIER-GOVERNANCE.md`.

   A namespace create naming `rask.tier` is refused 400, like any other reserved key. Nothing reads a tier anywhere. No
   compatibility read is kept (the estate is pre-production).
2. **The run rule is its own opt-in namespace property.** Its key is `rask.requires_run`, its only value `"true"`.
   - **Who declares it.** The namespace's project admin declares it at create (`can_administer` on the project), or the
     estate admin where no project owns the namespace (`can_declare_unowned_run_rule` on the estate root). Dropping it
     takes the catalog's Overwrite and the same admin, as a tier did.
   - **Inheritance.** Every namespace beneath one that declares it is bound by it, whatever it declares itself.
   - **What a write must carry.** Under it, every write that adds data names its run and inputs. The rule reuses the
     tier's mechanism unchanged:
     - catalog doors: the spec Context headers `x-rask-run-id` and `x-rask-inputs`;
     - stock commits: the `rask.*` transaction properties at `version/create`.

     It also keeps the same refusals: `update`, `add_columns` and `register` are refused 406 under the rule, and so is a
     rename into a namespace under the rule from one that is not.
   - **The judge.** It is `catalog.core.write_judge` (it judges every write door, as `tier_policy` did). It audits
     `write_judge` with `requires_run`.

   Nothing reads the rule from a name.
3. **Labels a project defines.**
   - **Definitions.** A project's admin defines its labels at
     `POST /management/v1/projects/{project}/labels/define`. Each has a name, a scope (`namespace`, `table`), a kind
     (`marker`, `free_text`, `enumerated` with `allowed_values`) and a description.
     - The scope and allowed values only grow, and the kind never changes, so every attached label stays valid.
     - `POST .../labels/{name}/delete` refuses 409 (code 3) while any object of the project carries the label.
     - A project member or the estate admin reads the definitions (`GET .../labels`). Anyone else is answered the
       missing project's 404.
   - **Attachments.** An object's owner attaches and removes labels: `POST /management/v1/{table|namespace}/{id}/
     labels/{set,remove}`, at the new `can_label` relation (`owner_effective`, the protection rung's twin, under its own
     name). The value is judged against the definition. `labels/describe` reads them at `can_get_metadata`.
   - **Finding labelled objects.** `GET .../labels/objects?label=` lists the project's labelled objects the caller may
     see. Each is judged on its uuid and named as it is named now.
   - **Records.** Two tables of the catalog's database (ADR 0230, revision 0018):
     - `rask.label_definitions`, one row per name of a project, unique by (project, name), a child of the project's
       row, so the project's delete deletes them;
     - `rask.labels`, one row per label an object carries, a child of the object's row in `rask.governed_objects`
       (keyed by its uuid) and of its definition's row.

     A rename keeps an object's labels; the object's end and its definition's delete each delete them by cascade, in
     their own transaction.
   - **Announcements.** Each change is announced untargeted: `label_defined`, `label_deleted`, `table_labelled`,
     `table_unlabelled`, `namespace_labelled`, `namespace_unlabelled`.
   - **Labels grant and refuse nothing.** No door reads one to decide.
4. **The console shows and filters by labels where it showed tiers.** It lists the definitions on a project's page, shows
   and edits an object's labels on its Overview, and gives the Tables and Namespaces lists a label column and filter.

## Not taken, stated

- **Labels on warehouses and columns.** A project's warehouse is the project's own tenancy, and a column already carries
  `rask.classification`, which authorizes (LH-058). Neither is asked for here.
- **Inherited ("effective") labels.** A namespace's labels are not answered as its tables'. The listing finds what each
  object carries directly. A completeness sweep reads the namespaces too.
- **Per-definition delegation of who may apply a label.** The object's owner applies any label of its project.
- **A label read by a policy.** Labels authorize nothing. Contracts (LH-594, #832) are the governed rules a table carries.
- **A label kept past its definition.** A definition's delete deletes every label attached under it, after refusing
  while a standing object carries it; an object in the trash does not hold it, and comes back from an undrop without
  that label. A name defined again is another definition, which no label attached before carries. An attach holds the
  definition's row and a table's row under a key-share lock, so neither is deleted while the label is written; a
  namespace may hold no row until a label is attached, so its attach writes one, and re-resolves its name after the
  write, taking the label (and the bare row) back where the namespace ended meanwhile; a namespace in the trash keeps
  it. An attach that stopped before that read leaves the label on a namespace nobody can address, so a definition's
  delete reads each carrying namespace's name first and takes back the label of every one its name no longer holds.

## Consequences

- **The vocabulary is the user's.** A project that wants bronze, silver and gold defines an `enumerated` label for them.
  One that wants the run guarantee declares `rask.requires_run` on the namespaces its derived data lands in.
- **Four facts:**
  - GitOps: definitions and attachments are made at doors any producer's repository can call idempotently, and nothing
    is live-only.
  - Cloud native: no new workload.
  - Lance-namespace idiomatic: the run rule is a namespace property, labels are catalog records over the uuids of
    lance-namespace's objects, and no vocabulary Lance lacks is imposed.
  - Zero trust: the admin and owner rungs set them, and labels grant nothing.
