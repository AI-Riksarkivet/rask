# 0181. A client signed in for itself is a machine principal (2026-10-27)

**Status:** accepted, amended by
[ADR 0208](0208-a-person-is-named-by-their-issuer-and-subject-at-any-openid-provider.md): the machine is
`<issuer's idp id>-client~<client id>` at any OpenID provider, and that record holds how a client's token is told from a
person's. At a Dex named `dex` it is `dex-client~<client id>`.

## Context

A pipeline outside Kubernetes has no ServiceAccount to present. Without an identity of its own it signs in as a person, with a
password, and its writes are attributed to that person. OAuth 2.0's client-credentials grant gives it one.

## Decision

1. **A client-credentials token is a machine principal.** With Dex, a token carrying no federated claims is admitted when its
   `sub` encodes exactly the client its `azp` names. A person's `sub` always encodes a connector and the issuer's signature
   binds both claims, so no person's token passes for a client.
2. **Whether a principal is a machine is read from its key alone**, so every reader answers it with no settings at hand, and no
   connector may be mapped to a machine's idp id. A machine is never seeded owner of what it creates, never addressed as a
   person, and names the person who administers a project it creates.
3. **Any client the issuer admits for the lakehouse's audience authenticates, and OpenFGA alone authorizes it.** No list of
   clients stands in front of the door, as with ServiceAccounts.
4. **The platform's identity provider declares the clients.** With Dex that takes v2.46.0 or later, `client_credentials` in
   `oauth2.grantTypes`, and each pipeline a confidential client the audience client lists in `trustedPeers`. Dex sets grants
   for the whole issuer and not per client, so `trustedPeers` is what limits which clients reach the lakehouse.

## Consequences

- A pipeline off the cluster writes as itself, on grants to its own principal, and its commits name it.
- A client's token lives as long as the platform's issuer sets. A pipeline fetches a fresh one per run.
- A production client's secret is the platform's, in its secret store.
