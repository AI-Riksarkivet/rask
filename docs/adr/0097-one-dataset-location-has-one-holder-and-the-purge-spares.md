# 0097. One dataset location has one holder, and the purge spares bytes any id resolves to (LH-204, 2026-10-05)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): the claim on a
location is the table's row in the catalog's database, which replaced the claim object, its lease and its takeover.

**Problem.** The `dir` backend arbitrates only the adding of an object id
(`lance_docs/ns_catalog/catalog/dir/index.md` § Manifest Table Commits). A register at a location another id holds
commits, and two deregisters of one id both succeed. Eight concurrent renames of one table all succeeded and left eight
live ids on one dataset, and a destructive drop of any of them deletes the bytes the rest resolve to.

**Decision.** Each location has one holder.

- Of several concurrent renames of one table, one wins and the rest answer 409 (code 14).
- A register over a held location is refused 400, and an undrop over one 409.
- A recoverable drop keeps the location for the dropped table, so nothing else registers over bytes someone can still
  restore. What ends the table releases it.
- A location may not equal, contain or lie under another's.

**The purge asks about bytes, not ids.** Before it deletes a dropped table's bytes it reads the location of every live
table, and spares a location any of them holds, contains or lies under. A check on the id alone deletes bytes a rename or
a register has attached under a new id. A destructive drop is refused 409 for the same reason.

Lakekeeper refuses an overlapping location inside its create transaction; this is the same rule.
