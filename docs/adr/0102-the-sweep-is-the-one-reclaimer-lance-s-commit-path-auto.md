# 0102. The sweep is the one reclaimer: Lance's commit-path auto-cleanup is closed (LH-245, 2026-10-05)

**Status:** accepted, amended by [ADR 0204](0204-maintenances-commits-are-the-catalogs-and-its-vend-puts-nothing.md) (the
commit that removes the keys is the catalog's, which maintenance's pass asks for).

**Problem.** Lance can delete old versions inside the commit of whoever writes, every N commits, when a table's manifest
carries `lance.auto_cleanup.*` keys (`lance_docs/lance/guide/read_and_write.md`). One ordinary append can then remove a
table's history. That deletion passes none of maintenance's gates, holds included, runs as the writer, and is recorded
nowhere.

**Decision.** Maintenance is the only reclaimer. No policy arms the lane, and a table found carrying any key under the
prefix has them all removed before its pass does anything else. Every key goes, not only the two Lance's own
`disable_auto_cleanup` removes, which leaves `lance.auto_cleanup.retain_versions` behind. The commit is made only when a
key is present, because removing nothing still commits a version.

How the commit doors close the window between passes is
[ADR 0103](0103-every-committing-door-disarms-the-ref-first-the-sweep-is.md).

**Alternative.** Allowing the lane where maintenance is a table's only writer. Nothing can establish that: any client may
commit to a table maintenance also maintains.
