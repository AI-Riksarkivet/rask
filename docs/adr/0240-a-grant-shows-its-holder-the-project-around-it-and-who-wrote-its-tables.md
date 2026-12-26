# 0240. A grant shows its holder the project around it, and who wrote its tables (2026-12-26)

**Status:** accepted.

## Context

A grant on a table shows its holder the namespaces and the warehouse the table lies in, and stopped short of the project. Somebody who
was given one table and is no member of its project was told "No project that you can see" for the project they were working in. The
console found that project for them through the warehouse's record, and its page then refused them.

A table's history and lineage say who wrote each version by principal key. The names door told a name only to who had been given the
key by a membership or by a list of grants, so whoever reads a table saw a code where the writer's name belongs.

## Decision

- **Whoever sees something in a project sees the project.** `can_get_metadata` on a project is held by its members, by who holds
  `role_creator`, `modifier` or `describer` on it, and by whoever sees a warehouse of it, which a grant on anything in that warehouse
  already shows.
- **They are answered as somebody who sees it, and no more**: the project's record, the warehouses they may see, its commits on the
  tables they may see, the labelled objects they may see, and their own grants. Who administers it and who protected it are `null` for
  them. Its members, roles, label definitions, policies and everybody's grants are answered to whom they were answered before.
- **The link between a project and its warehouse is stored in both directions**, `project` on the warehouse and `child` on the project,
  as a warehouse's and a namespace's links already are. One function writes the pair, a tuple migration adds the second half to an
  install that has only the first, and the drift report finds and repairs a warehouse that lacks either.
- **Whoever may read a table is told the names of those who wrote it.** The names door reads them from the provenance rows of the tables
  the caller holds `can_read_data` on. Somebody who may only see that a table exists still sees the key.

## Consequences

- A person who was given one table finds its project in the list and the switcher, and its page says that they see only what they were
  given.
- A project can now be seen through any grant inside it, so a check that ends in "no" would read everything it holds. Whether somebody
  sees it is therefore read from what they hold (ADR 0237).
- A project's `access/list` names under `can_get_metadata` who holds it on the project, and says with `also_held_beneath` that others may
  see the project through a grant inside it. So a reviewer is not told there who was given a single table.
- A 200 from a project's `my-permissions` no longer says that the caller is a member.
- A project's commits are answered `complete: false` to whoever is shown only part of it, whether or not one was left out. A complete
  page would tell them when a table they may not see is written.
- A reader of a table learns who works on it by name, or by email where the issuer gives no name.

## Considered options

- **The console joins the projects from the warehouses**, as it did: every other client would have to, and the project's own doors would
  go on refusing whom the listing led there.
- **A name for every key, to everybody who is signed in**, as Lakekeeper answers its user search: a person given one table would read the
  whole estate's directory.
- **A writer's name to the project's members alone:** the reader who was given one table is the one who does not know its writers.
