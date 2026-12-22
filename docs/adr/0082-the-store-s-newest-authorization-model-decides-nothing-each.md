# 0082. The store's newest authorization model decides nothing; each component uses the model its image carries (LH-201, 2026-09-28)

**Status:** accepted.

**Problem.** An OpenFGA store keeps every model ever written to it, and the newest is whoever wrote last. An older image
that provisions its own model makes its narrower one the newest, and a service that takes the newest then judges by rules
its image does not carry.

**Decision.** The newest model is authoritative for nothing. Each service, the chart's model hook and the bootstrap of the
first admin find the model in the store's history whose canonical body equals their image's `model.json`, and use its id.
The hook and the catalog write a body only when the store has never held it, relations removed included, and before the new
pods start. A downgrade therefore changes the rules of the downgraded image's own pods and nobody else's. A check that the
store is right asks whether it holds the checkout's body, not whether that body is the newest.

**Alternatives.**

- Refusing to write a body found below the newest, as a downgrade. Position in the history cannot mean that: after an old
  writer restarts, its narrower body is the newest and the current one sits below it, so the rule freezes the store on the
  old model.
- Refusing a body that removes a relation the newest one defines, and answering with the newest's id. The service then
  checks against rules its image does not carry.
- Pinning a model id in configuration. It contradicts the rule that the image names the model.
