# 0237. What a caller sees is read from what they hold, and a listing judges a bounded number (2026-12-20, widened 2026-12-26)

**Status:** accepted. OpenFGA's list of what the caller sees decides which projects, warehouses and namespaces are answered, and
narrows which tables a listing judges. Each table it answers is judged on its own object.

## Context

`GET /v1/namespace/$/list` answers the warehouses a caller may see. On a warehouse, `can_get_metadata` includes a grant anywhere
beneath it, so OpenFGA refuses only after walking the warehouse's whole subtree. Judging every warehouse makes the listing's cost grow
with the estate, not with what the caller may see: for a caller who sees one warehouse of 101 it answered p50 2.0 s and p99 4.4 s under
load.

One such check can be too much by itself. Each read of the walk holds one of OpenFGA's datastore connections while it waits for the
next, and ListUsers of who sees a container walks the same way. With the chart's 10 connections and a warehouse of 10 namespaces with
50 tables each (measured 2026-12-26), the check of somebody who sees nothing in it ended at OpenFGA's 3 s deadline, on v1.18.3 and on
v1.23.1, and nobody else was answered meanwhile. One ListUsers of who sees the warehouse left v1.18.3 answering nobody for the minute
it was watched, and v1.23.1 for 3 s.

OpenFGA ends a ListObjects at its deadline and answers what it found by then as a success (read at v1.18.3).
ListUsers does the same: at a 1 ms deadline v1.18.3 answered 200 with 882 of 900 users, and ListObjects with 400 of 801 objects, and
neither answer said it was cut (measured 2026-12-22).

`GET /management/v1/tables` has the same shape over tables. With 150,003 tables in 102 warehouses, a caller who sees three was refused
503 at the request's 300 s deadline after 32,000 checks, as was one who sees a single table, or 50,000 that sort last (measured
2026-12-22, host load about 40).

## Decision

- **Whether a caller sees a project, warehouse or namespace is never asked as one check.** `fga_reads` asks OpenFGA whether they hold
  sight on the container or above it (`visible_from_above`), at a cost that does not grow with what lies inside. For those answered no
  it asks for ListObjects of the containers the caller sees, which expands from their own grants: 2 to 28 ms in a project of 20,000
  tables, also for a caller who reads 2,000 of them one by one. A container the whole list names is seen, and one it leaves out is not.
- **A list that is not whole never becomes a "no".** One that stopped at its deadline is answered 503. One that stopped at its
  1,000-result cap leaves what it does not name to a check of its own, so only a caller who sees 1,000 containers of a type can still
  cause a walk.
- **Who sees a container is listed from above only.** Its `access/list` names who holds sight there or above, and says with
  `also_held_beneath` that whoever holds a grant on something inside sees it too.
- **A listing whose candidates may mostly be hidden asks OpenFGA's ListObjects first**, and takes as candidates only what it lists.
  The root listing and `/management/v1/warehouses` narrow to the caller's warehouses, `/management/v1/projects` to its projects, a
  container's namespaces to the caller's, `/management/v1/maintenance/due` to the tables it maintains. `GET /v1/table` and the table
  search narrow to the caller's tables, or, when that list is not whole, to its warehouses: whoever sees a table sees its warehouse.
- **`GET /v1/table` and the table search page the catalog's table rows by one rule.** A row whose create, register or deregister is
  unfinished is answered only while its name opens it, and only such a row costs store requests.
- **The list decides the projects, warehouses and namespaces, and only narrows the tables.** A check of a container would ask for the
  same list again. Each table served is still batch-checked, so a wrong list can hide a table and never show one. Every page is audited.
- **The list is trusted only when it is whole**: answered before OpenFGA's deadline and under its 1,000-result cap. Otherwise the
  listing is not narrowed, and each candidate is judged by itself.
- **One request judges at most 1,000 candidates**, the size of the largest page, and answers what it found with a page token. So a page
  may be short, or empty, while more follow. A caller who sees everything still gets full pages; 1,000 checks took 6.6 s on that host.
- **A page token is sealed.** It holds the key of the last candidate judged, which may name an object the caller may not see. It is
  encrypted (AES-SIV) under a key derived from the catalog's commit-id key, bound to its listing and padded to a multiple of 256 bytes, so
  it does not tell the name. The key itself resumes the listing, so it holds even when the object it names has gone by the next page. The due list
  and the labelled objects page on a bare uuid, which names nothing, and stay readable.
- **The deadline is one chart value**, `auth.fgaListDeadline`, given to OpenFGA for ListObjects and ListUsers and to the catalog. A render
  where they differ is refused. Against the platform's OpenFGA it names that server's deadline.

## Consequences

- On the same estate the caller who sees three tables is answered in 0.07 s with 3 checks, the one who sees one in 0.03 s, the describer
  of 50,000 gets its first 1,000 in 8.4 s, and the estate's owner is as fast as before (6.6 s).
- The listings of a namespace's tables, a warehouse's trash, a project's labelled objects and the erasures are bounded and not
  narrowed: a caller who sees one item of a very large one reads several empty pages.
- While OpenFGA is too slow to finish the caller's list, a door on a container that the caller sees only through something inside it is
  answered 503, and so is a listing of containers. Whoever holds sight from above is answered as ever.
- A catalog with no secret store seals tokens under a key of its own process, so a restart or another replica refuses them 400, as does
  a rotation of the commit-id key. The reader starts the listing again.
- A listing whose list was cut costs at most 1,000 checks a request, and `openfga_list_objects_possibly_truncated` is logged each time.

## Considered options

- **OpenFGA's experimental `weighted_graph_check`:** on v1.23.1 the same check ended at the deadline already with 10 namespaces of 20
  tables each.
- **More datastore connections for OpenFGA:** each open read of the walk holds one, so a larger container would need more again, and the
  platform sizes its own OpenFGA.
- **Filter by project first:** a grant on one table shows its whole project, so every warehouse of that project would still be judged,
  where OpenFGA's list of the warehouses leaves the others out.
- **A token that is a uuid the server looks up:** a warehouse and a project have none, and a row gone or renamed by the next page would
  lose the listing's place.
