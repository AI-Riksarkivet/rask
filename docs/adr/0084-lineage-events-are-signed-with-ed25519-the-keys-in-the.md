# 0084. Lineage events are signed with Ed25519, the keys in the store (LH-064, owner 2026-10-02)

**Status:** accepted, amended by [ADR 0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md) (each
pod reads its key under its own login to the secret store).

**Problem.** Who an event says wrote it is a claim until something proves it, and more than one consumer has to check.

**Decision.** A producer signs its event with an Ed25519 key of its own, kept in the secret store, and the signature rides
inside the event as the facet `rask_signature`. A verifier reads published public keys only. An identity's private key is
readable under that identity's own store role and no other.

**Alternatives.**

- A symmetric signature (HMAC). Its verifier holds the key that forges what it verifies, so every new verifier is a new
  forger.
- OpenBao Transit, which keeps the private key inside the store. It makes a durable store part of every signature.

**The prefix.** Only the signature facet carries `rask_`, which the OpenLineage spec requires of a custom facet. The
author, lance and model facets keep their names: renaming a facet that a separately deployed consumer reads makes that
consumer skip events until both sides have moved.

**Rotating a key** takes `bao kv metadata delete`. After a soft `bao kv delete` the store's seed cannot tell a deleted key
from an unreadable store, and refuses.
