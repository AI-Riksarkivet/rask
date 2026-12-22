# 0203. A lakehouse process tells the truth about itself: supervised loops, readiness from memory, the caller judged before the body (2026-11-12)

**Status:** accepted.

## Context

Kubernetes can act only on what a pod reports.

- A Rust panic in pylance reaches Python as a `BaseException`, so a loop that catches `Exception` dies silently inside a Ready
  pod.
- A readiness probe that waits for a request thread fails on every replica together when slow doors hold the pool, though nothing
  failed.
- FastAPI reads and parses a route's body before it solves any dependency, authentication included. It also turns an `Exception`
  raised while it reads a body into a 400 of its own.
- A door undoes half-done work in its `except` blocks, which a cancellation would skip.

## Decision

1. **Every background loop is supervised.** One that ends while its process serves ends the process: one CRITICAL
   `background_work_ended` line naming the loop, at most 3 s for telemetry to leave, then exit 70. Each loop waits out its own
   dependency's failures, so only a fault no loop handles ends one.
2. **A panic inside one maintenance pass is that task's failure**, delivered again and counted, while the worker serves on. A
   panic inside a request is answered 500 code 18, and the process serves the next request.
3. **Readiness answers from memory.** Each dependency is read on a loop of its own, and `/readyz` answers the stored verdicts.
   - The catalog's object store and OpenFGA are required: while one does not answer, the replica answers 503 and leaves the
     Service.
   - The bus, the secret store and the catalog's database are reported and never gate. A door that needs one answers its own 503,
     which a replica out of rotation could not answer at all, and every other door serves on.
   - Maintenance gates on nothing it reads.
4. **The app factory installs every request layer, once**, in one order, and takes the body cap and the request deadline as
   required arguments.
5. **The caller is judged from its headers before its body is read.** A refused caller costs none of its body and holds no write
   seat.
6. **A request past its deadline is answered, and its door is never cancelled.** The deadline is 300 s by default.
   - One whose commit had begun is answered 500 code 18, naming an unknown outcome; the commit may land.
   - One whose commit had not begun is answered 503 code 17, and a commit its door would begin later is refused, so the 503 stays
     true for the catalog's records. A Lance commit and an OpenFGA write are outside that guarantee, and the 503 tells the caller
     to read before retrying.
7. **Every lifespan releases what it acquired through one exit stack**, in reverse order, its loops stopped first.
8. **Every issuer's keys are refreshed in the background and served whatever their age.** A token naming a key the held set lacks
   fetches once, paced, so an identity-provider outage serves the last keys read.
9. **A body a gate cannot parse is the caller's malformed request**, 400 code 13.

## Consequences

- A dead loop restarts its container instead of leaving a Ready pod that does nothing. A native panic costs one delivery or one
  request, never the replica.
- A shared outage of the store or OpenFGA takes every catalog replica out of rotation: the Gateway answers its own 503, and
  recovery lags the dependency by up to about 20 s.
- A door past its deadline holds its thread and memory until it ends.
- The admission step rests on FastAPI's dispatch and body read, so a FastAPI upgrade that moves either is caught by the tests that
  drive both over a socket.
