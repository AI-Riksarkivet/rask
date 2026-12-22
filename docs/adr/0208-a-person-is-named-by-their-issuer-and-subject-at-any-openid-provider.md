# 0208. A person is named by their issuer and subject at any OpenID provider (2026-11-15)

**Status:** accepted.

## Context

The identity provider is a platform service the lakehouse names and never bundles, so a claim only one vendor issues cannot be what
names a person. OpenID Connect Core makes `sub` "a locally unique and never reassigned identifier within the Issuer", and the
issuer's signature binds `iss` and `sub`.

A client signed in for itself is told less uniformly. RFC 9068 § 2.2 gives its access token a `sub` that identifies the client.
Keycloak issues the id of a hidden service-account user instead, with a `client_id` claim. Entra marks such a token with the
optional claim `idtyp: app`.

## Decision

1. **A person is `<idp id>~<subject>`.** The deployment names the issuer's idp id (`auth.oidc.idpId`). The subject is the first of
   the issuer's subject claims (`auth.oidc.subjectClaims`) the token carries, or `sub` when none is named.
2. **Dex's connector map is the one alternative rule for an issuer.** A Dex brokering several providers may name each connector's
   idp id instead (`auth.oidc.connectors`), so each connector's people keep apart and a renamed connector re-keys nobody. Subject
   claims are refused beside it.
3. **Several issuers are allowed** (`auth.oidc.providers`), each with rules of its own. A token is named by the rule of the issuer
   its verified `iss` is. Two issuers never share an idp id, so their people never share a namespace.
4. **A client signed in for itself is `<idp id>-client~<client id>`**, so one client id at two issuers is two machines. Every idp
   id ending in `-client`, and `kubernetes`, names machines, and no person's idp id may.
5. **How a token is told as a client's is the issuer's.** Where the deployment names the issuer's client marker, a token carrying
   it is a client's. Otherwise a token is a client's when its `sub` is the `client_id` it names, or Dex's encoding of the client
   its `azp` names. `azp` alone is never compared with a raw `sub`: every id token names its client there, so a person who could
   pick their `sub` would read as that client.
6. **The console asks for Dex's `federated:id` scope only under a connector map.**
7. **Token exchange is out of scope.** A token exchanged for the lakehouse's audience is a token like any other at the door.
8. **A bad issuer entry is refused at render as at boot**: one that is not https, one named twice, a shared idp id, or a marker on
   a claim every token carries.

## Consequences

- Every issuer, idp id, subject claim, connector map and client marker is a chart value, and the identity providers are any
  vendor's.
- A provider whose client tokens carry no mark, and whose client `sub` is not the client's, names such a client a person until the
  deployment names its marker. Entra's `idtyp` is one a tenant turns on.
- Under a client marker, a person's token that carries the marked claim is read as a client's, so the marker is chosen from what
  that issuer puts in its client tokens alone.
