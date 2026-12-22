# 0216. The events poll reads the control stream by sequence, and any catalog replica answers it (2026-11-16)

**Status:** accepted. Supersedes ADR 0028, and the ring buffer of ADR 0027.

## Context

A cursor that one replica issued from a buffer of its own means nothing to another, so the Service has to pin each caller to one
replica. The pin reaches every caller, not only the poll: under load one replica of four ran at its CPU limit while the others
idled.

## Decision

1. **The poll reads the control topic's stream by sequence**: the messages after the caller's cursor, at most
   `events.PAGE_SIZE`, and for a new caller the last that many. The cursor is the stream's sequence, the same on every
   replica. `reset` says the stream no longer holds what came after the cursor.
2. **The poll serves what the control doors admit**, judged at the read. An event whose signer's keys cannot be read yet ends the
   page before it, so it is served once they can and is never passed over.
3. **The lane is the refusals' alarm.** Each replica follows the topic, judges each event once and counts a refusal, whether or not
   a console polls. It buffers nothing.
4. **The catalog Service has no session affinity.** Nothing a replica holds is needed by another.

## Consequences

- A poll costs one read of the subject's last message and one per message after the caller's cursor.
- Every replica judges each event twice, once following and once serving.

## Considered options

- **A shared buffer in a NATS key-value bucket:** the stream already is that record, and a second copy adds a writer.
- **Keep the affinity and add replicas:** the affinity is why added replicas served no more.
