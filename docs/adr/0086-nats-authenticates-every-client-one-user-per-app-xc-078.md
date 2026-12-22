# 0086. NATS authenticates every client, one user per app (XC-078 slices 2 and 3, owner 2026-10-04/05)

**Status:** accepted, amended by [ADR 0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md): a
lakehouse pod's user is a session the bus's signer grants to its ServiceAccount token, not a stored credential.

**Decision.** Every connection to the bus authenticates, and each connection a service opens has a user of its own. The bus
runs in NATS operator mode, which is what gives each user its own publish and subscribe rights. A user's rights are its
row of `nats.auth.users`, and the server enforces them.

- **Rights are measured, not derived.** `dagger call nats-auth` runs the rendered table against a real nats-server and
  judges by the server's log. A table derived from reading the client was wrong in 35 places.
- **A grant exists only while something uses it.** One that only an optional feature needs sits under
  `nats.auth.flagged` and is rendered with that feature's flag.
- **No service may create a consumer.** The bus checks a consumer's deliver subject against no grant of its creator, so a
  create grant on one stream can deliver into another (measured on nats-server 2.15.2). The chart's stream Job declares
  the consumers.
- **Each service takes its replies under an inbox of its own** (`_INBOX_<user>.>`), and no service holds `_INBOX.>`.

In production the platform runs NATS and provisions the users, which `nats.auth.provisioned` attests.
