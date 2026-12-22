# 0096. A write event names the commit the write made: version, ref and branch incarnation (LH-214, 2026-10-05)

**Status:** accepted.

**Problem.** A door that reads a table's version back after its write can read a concurrent writer's, and then the event
credits one writer with another's commit.

**Decision.** Every write door states the version its own commit made. It comes from the write itself: the handle's version
after the commit, the version in the response, or, for a response that names only a transaction, the commit that
transaction made. A commit that cannot be identified is announced with no version and no schema, never with the latest
snapshot's number.

**The ref is stated too.** A write on a branch names the branch, and a write on main names none, as Lance records main.

**A branch write also carries the branch's identifier.** A branch that is deleted and made again restarts its version
numbers, so its name and a version do not identify a commit. `lance.branchIdentifier` is the last uuid of pylance's
`branch_identifier` chain, minted when the branch is created. The branch listing and the branch and tag control events
carry it as well.

**Cost.** The identifier is read after the write, so a branch deleted and made again in between stamps the new one.
Lakekeeper builds its commit event the same way, from its own transaction.
