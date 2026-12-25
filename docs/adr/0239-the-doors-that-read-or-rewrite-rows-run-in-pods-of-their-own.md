# 0239. The doors that read or rewrite rows run in pods of their own (2026-12-25)

**Status:** accepted.

## Context

A request that reads or rewrites rows can need hundreds of MiB. One insert of 128 MiB took a catalog process from 279 to 792 MiB, and
eight at once took it to 3.7 GiB (measured 2026-12-25, with no memory limit). No single request can end a catalog pod, but several at
once can fill it. Kubernetes then ends the pod, and with it everybody else's permission checks, lists, describes and commits.

## Decision

- **The chart runs the catalog as two Deployments of one image, under one ServiceAccount.** `<release>-catalog` answers every door but the
  row doors, and runs the timers, the backfills and the control lane. `<release>-catalog-rows` answers the row doors, runs none of that
  background work, and has a memory limit, replicas and an autoscaler of its own.
- **A row door reads or rewrites a table's rows**: create, insert, merge, update, delete, query, count, explain, analyze, the change feed,
  blobs, add and alter columns, an index's statistics, an erasure and its verification. `CreateTableVersion`, by which a client commits
  what it has written itself, is not one, and what it reads to judge the commit is bounded.
- **The catalog passes a row door's request on whole** to the rows pods' Service: the path as it was sent, the headers with the caller's
  bearer, and the body and the answer as streams. The rows pods do everything the request needs: they authenticate it, check its permission,
  commit, audit and announce. So no pod takes another's word for who the caller is, and a client knows one address, whether it comes
  through the Gateway or from inside the cluster.
- **The pass-through lies inside the request's trace and outside the deadline, the body limit and the write limit**, which are the rows
  pods' own. It waits for an answer a little longer than their deadline.
- **Each request takes a new connection, made with aiohttp.** The Service then spreads the requests over the rows pods. aiohttp reads an
  answer while it still sends the body, so a 413 or a 429 reaches the caller at once; httpx (0.28.1) reads none until the whole body is
  sent, and left a caller that sent `Expect: 100-continue` without an answer. aiohttp (3.14.5) holds the headers back until the body's first
  piece, so the pass-through sends an empty one first: a caller that has sent only its headers is judged by them and answered.
- **When the rows pods do not answer, the caller is told what it may do.** Where nothing can have been written, or where sending the request
  again is safe, the answer is 503 code 17. It carries `Retry-After: 5` where no connection was made, the door only reads, or the write's body
  had not been taken whole, and `Retry-After: 60` where a write carries an `Idempotency-Key` its door honours: a killed attempt holds its key
  that long, and the request sent again earlier is refused 409. Any other write, and a create with `mode=Overwrite` even with a key, is
  answered `CommitOutcomeUnknownError` (500 code 18, ADR 0230): the caller reads the table, then sends a new key. An answer that has begun
  ends with its connection.
- **A process with no rows address serves the row doors itself**, as the tests and the lanes run it.

## Consequences

- A small query, a count and an insert take 2 to 3 ms longer (measured 2026-12-25 between two processes on one host).
- A heavy request can still end the rows pod it runs in, and with it the other requests of that pod, which are answered as above.
- The catalog reports the rows pods in its readiness and never requires them, so at the first upgrade to this release the new catalog pods are
  Ready, and the pods that served the row doors are ended, before a rows pod answers: until one does, every row door answers 503 with
  `Retry-After: 5`, and on a cluster that cannot place them it stays so (alert `CatalogRowsPodsNotAnswering`). In every later upgrade the old
  rows pods serve until the new ones are ready.
- A row door refuses 400 a request with a header value that is not UTF-8 text.
- The catalog's database, the bus and the secret store hold the sessions of both Deployments.
- A request that is passed on is one trace with a server span in each service, and each service counts it in its own request figures.

## Considered options

- **A second container in the catalog's pod:** a pod is ready only while all its containers run (Kubernetes v1.36,
  `GenerateContainersReadyCondition`), so ending the rows container would take the whole pod out of its Service, for longer each time.
- **A route of their own at the Gateway:** a row door is told apart by the end of its path. That needs a regular expression, which the
  Gateway API leaves to each implementation, and a caller inside the cluster would miss it.
- **A child process with a memory bound of its own:** both processes share the container's cgroup, so the kernel may end either, and no
  limit is declared for the child.
