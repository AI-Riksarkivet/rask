# 0083. A service is the ServiceAccount its projected token names (LH-220, D1, 2026-10-02)

**Status:** accepted.

**Problem.** A shared token plus a header naming the caller lets any holder of the token claim to be any service. A static
token per service needs its verifier to read every peer's secret.

**Decision.** Each service presents its pod's projected ServiceAccount token, made for the door's audience, valid 600 s and
read again on every request because the kubelet rotates it. The door verifies it offline against the cluster issuer's keys
and maps the token's full username, `system:serviceaccount:<ns>:<sa>`, to a subject through an exact map rendered from the
chart. The map is what binds a token to one subject: signature and audience alone accept every account in the cluster that
carries the audience. OpenFGA then authorizes the subject like a person.

**A door bounds the lifetime a token was minted with.** The issuer signs whatever lifetime a TokenRequest asks for
(`kubectl create token --duration 8760h`), and offline verification cannot see that the token's pod or account is gone.
A door therefore refuses a token whose `exp - iat` exceeds `RASK_SA_MAX_TOKEN_SECONDS` (chart
`auth.serviceAccountMaxTokenSeconds`, 3600, a TokenRequest's own default), whatever is left of it.

**Cost.** A deleted pod's token is accepted for up to 660 s, and a deleted account's for at most an hour. One pod is one
identity.

**Alternatives.**

- TokenReview on every request closes that window, but it needs auth-delegator on every door and makes the API server a
  dependency of every call.
- Requiring a pod-bound token shuts out a client running outside the cluster, whose token is minted for its account.
