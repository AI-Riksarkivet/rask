# 0085. The bus doors verify LH-064's signatures before they act (XC-078 slice 1, owner 2026-10-04)

**Status:** accepted, amended by [ADR 0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md) and
[ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md): a door is a service's own
consumer on the bus, and the doors are the catalog's control lane, its commit feed and maintenance's commit lane.

**Problem.** The bus says who may publish on a topic, not who wrote a given event, and a door acts on what the event says.

**Decision.** A door verifies the producer's signature ([ADR 0084](0084-lineage-events-are-signed-with-ed25519-the-keys-in-the.md))
against its published key before it acts. Only an event the door would act on is verified, so an ignored event costs no
key read. A control event carries its `rask_signature` at the top level, and one signed for a person names that person in
`onBehalfOf`.

`signing.doors` sets the mode:

- `enforce`, the default: a refusal is acknowledged and counted, and nothing acts on the event. It is not asked for again,
  since no redelivery can sign bytes already published.
- `observe`: the door acts as before and counts what it would refuse. It is the soak for a change to who signs.
- `off`: nothing is verified.

**What a door does when it cannot tell.** A key list that cannot be read says nothing about the signature, so the event is
judged again later. So is an event naming a key id the door has not seen yet: refusing it would lose a genuine event
signed with a key published moments before. The cost is that a flood of such forgeries can hold a lane, so the catalog's
control lane, whose stream delivers an event once, judges it again a bounded number of times and then gives it up as not
handled.

**What a signer does without its key.** It withholds its events and counts them, rather than send unsigned bytes. Nothing
signs on behalf of whoever wrote a row or an object it finds, because that would sign a forgery.

Every refusal counter exists at 0 from the start: a cumulative counter born at 1 hides a single refusal from `rate()`.
