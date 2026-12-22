# 0237. A listing narrows its candidates by OpenFGA's whole list, and judges a bounded number (2026-12-20, widened 2026-12-22)

**Status:** accepted. Each item a listing answers is judged on its own object; OpenFGA's list only narrows what is judged.

## Context

`GET /v1/namespace/$/list` answers the warehouses a caller may see. On a warehouse, `can_get_metadata` includes a grant anywhere
beneath it, so OpenFGA refuses only after walking the warehouse's whole subtree. Judging every warehouse makes the listing's cost grow
with the estate, not with what the caller may see: for a caller who sees one warehouse of 101 it answered p50 2.0 s and p99 4.4 s under
load.

OpenFGA ends a ListObjects at its deadline and answers what it found by then as a success (read at v1.18.3).
ListUsers does the same: at a 1 ms deadline v1.18.3 answered 200 with 882 of 900 users, and ListObjects with 400 of 801 objects, and
neither answer said it was cut (measured 2026-12-22).

`GET /management/v1/tables` has the same shape over tables. With 150,003 tables in 102 warehouses, a caller who sees three was refused
503 at the request's 300 s deadline after 32,000 checks, as was one who sees a single table, or 50,000 that sort last (measured
2026-12-22, host load about 40).

## Decision

- **A listing whose candidates may mostly be hidden asks OpenFGA's ListObjects first**, and takes as candidates only what it lists.
  ListObjects expands from the caller's own grants, so its cost follows them. The root listing and
  `/management/v1/warehouses` narrow to the caller's warehouses, `/management/v1/projects` to its projects,
  `/management/v1/maintenance/due` to the tables it maintains. `GET /v1/table` and the table search narrow to the caller's tables, or,
  when that list is not whole, to its warehouses: whoever sees a table sees its warehouse.
- **`GET /v1/table` and the table search page the catalog's table rows by one rule.** A row whose create, register or deregister is
  unfinished is answered only while its name opens it, and only such a row costs store requests.
- **The list only narrows the candidates.** Each item served is still batch-checked and the page audited, so a wrong list can hide
  an item and never show one.
- **The list is trusted only when it is whole**: answered before OpenFGA's deadline and under its 1,000-result cap. Otherwise the
  listing is not narrowed.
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
- The listings of one container's children (a namespace's tables and namespaces, a warehouse's trash, a project's labelled objects) and
  the erasure list are bounded and not narrowed: a caller who sees one child of a very large container reads several empty pages.
- A catalog with no secret store seals tokens under a key of its own process, so a restart or another replica refuses them 400, as does
  a rotation of the commit-id key. The reader starts the listing again.
- A listing whose list was cut costs at most 1,000 checks a request, and `openfga_list_objects_possibly_truncated` is logged each time.

## Considered options

- **Filter by project first:** a grant inside a project does not make the project visible in rask's model, so it would hide warehouses
  a caller may see.
- **A token that is a uuid the server looks up:** a warehouse and a project have none, and a row gone or renamed by the next page would
  lose the listing's place.
