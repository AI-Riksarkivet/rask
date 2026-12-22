# 0170. The catalog's store identity is its ServiceAccount: its own IO and every vend are sessions its token is exchanged for (2026-10-18)

**Status:** accepted, amended by [ADR 0175](0175-a-data-base-is-its-tables-storage.md) (a data base is reached under the
same identity, so no static pair remains) and extended to maintenance by
[ADR 0197](0197-maintenance-writes-only-under-a-vend-and-no-workload-holds-a-store-key.md).

## Context

A static key pair does not expire on its own, and whoever reads it holds the whole data plane until someone rotates it. The
catalog's pair would also be the parent of every credential a client is handed.

RustFS, like AWS STS and Ceph RGW, serves `AssumeRoleWithWebIdentity`. It verifies a token's signature, issuer, audience
and expiry against an OpenID provider, and with `RUSTFS_IDENTITY_OPENID_CLAIM_NAME=sub` and no role policy it grants the
canned policy the token's `sub` names and refuses a `sub` that names none. A session's request is allowed only where its
session policy and that policy both allow it. Measured on 1.0.3 with a stand-in issuer
(`scripts/rustfs_web_identity_measure.py`): another ServiceAccount's token, another audience, an expired token and a forged
one are each refused.

## Decision

1. **The catalog's identity at the store is its ServiceAccount.** Its pod projects a token for
   `objectStore.identity.audience`, which it exchanges at the store's STS for:
   - its own IO: a session of `objectStore.identity.sessionSeconds` (3,600 s), exchanged again in the background at half
     its life. A request never calls STS; it takes the held session, and one within 60 s of its expiry is refused 503;
   - each vend: a session of `vending.ttlSeconds` (900 s) narrowed by the per-table, per-tier session policy and named for
     the caller. The caller's own token never leaves the catalog.
2. **The development store grants a token the policy its subject names**, through the cluster issuer as its provider. A
   platform store's owner configures the same: on AWS, an IAM OIDC provider and the role `vending.assumeRoleArn` names.
3. **The store's identities are what git declares.** The provisioning hook's run after an upgrade removes every regular
   user and every policy rask owns that the chart no longer declares. The run before an upgrade prunes nothing, because the
   previous release's pods still serve. A policy rask does not own is never touched.
4. **One plug vends a credential, and it holds no key.** `vending.mode` is `web_identity` or `mode_b`, which vends nothing.
   A process that names a secret store signs with its token alone and refuses a key pair; the environment pair is the
   offline and Dagger lanes'.
5. **The issuer mirror serves the store as well as OpenFGA**, wherever the cluster's issuer is private.

## Considered options

- **`AssumeRole` signed by a user rotated through the secret store.** The key outlives every session it signs, and the
  rotation it needs is the problem, not the remedy.
- **A role policy on the provider**, RustFS's documented shape. Any pod may project a token for any audience as its own
  ServiceAccount, so every token for the audience would hold the catalog's data plane.
- **The caller's own token as the web identity.** It cannot serve a service principal, and the store would trust the
  people's identity provider.

## Consequences

- The catalog holds no store key, in its environment or in the secret store.
- The store's STS is on the catalog's path. An outage shorter than half a session refuses nobody; a longer one refuses the
  catalog's own calls once the held session ends, and every vend while it lasts.
- STS rides the store's own endpoint. An AWS deployment needs its regional STS endpoint, for which the chart has no value.
- RustFS ignores the session name; on AWS it lets CloudTrail read a vended session as the person or service it was for.
