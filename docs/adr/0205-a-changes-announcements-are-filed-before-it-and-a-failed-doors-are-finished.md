# 0205. A change's announcements are filed before it, and a failed door's are finished by the catalog (2026-11-12)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) §7: a filing is rows of
`rask.events_owed`, and the catalog's relay of those rows finishes what a stopped door left.

## Context

A door that changes state and tells people about it announces only after its change, so a change that did not happen is never
announced. An error or a process death between the two loses the announcement for good. A revoke loses the most: the person can no
longer see the object, so being named on the control lane is the only way they learn it.

The store shows whether a change landed. For a table it is whether the name resolves in `__manifest`, and for a grant whether
OpenFGA holds the tuple.

## Decision

1. **A door files what it will announce before its change**, each announcement with the evidence that shows its change landed. It
   marks each one owed once the change is made, in the change's own transaction where that change is a row of the catalog's.
2. **Every door that announces files**: the grant doors, a role's or a project's create and delete, an offboarding, a trash
   release, a table's declare, register, rename, drop, deregister and undrop, and the namespace and warehouse cascades.
3. **The catalog finishes what a stopped door left.** Once the door's lease (15 minutes) has passed, the relay judges each filing
   on its own reads, sends each announcement whose change landed, and deletes the rest.
4. **One change is one event across requests.** Before it files, a door reads what is filed on its object and announces a change
   an earlier request filed under that request's id. So a retry, the attempt it retries and the relay send one event, and its
   reader keeps the first copy.
5. **A name alone is no evidence that a table was retired**, since a rename frees a name with the table alive. The doors that
   retire a table file its uuid, and the table's row says whether it was retired: it is gone, or kept only until the bytes are deleted.
6. **In a bucket the store itself says does not exist, no name leads to anything.** A filed end that is judged by a name or a ref is
   landed there, and a filed create or change is not, so a filing never waits for a bucket that is gone.

## Consequences

- An announcement from these doors is delivered at least once.
- Evidence is what the store shows when the relay reads it. A change undone before then is not announced.
- The store cannot tell which actor made a change, so another caller's change can satisfy a dead door's filing. The event is then
  attributed to whichever copy reaches the reader first.
- A change undone and made again within the lease can reuse the first one's id, and its reader drops it as a duplicate.
- A filing whose evidence this code cannot read exactly is never judged: nothing of it is sent, and it is removed and counted
  (`CatalogEventsFilingDeletedUnread`).

## Considered options

- **Announce after the change, best effort:** a lost revoke tells nobody, and the person finds out from a 403 in the middle of
  work.
