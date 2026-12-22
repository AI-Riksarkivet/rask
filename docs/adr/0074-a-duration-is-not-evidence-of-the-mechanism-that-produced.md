# 0074. A duration is not evidence of the mechanism that produced it (2026-09-22)

**Status:** accepted.

**Decision.** A finding that names a mechanism carries a measurement that could have told it apart from its neighbours, not
only one consistent with it.

**Why.** A 324 s gap in a queue after a worker restart was attributed to the consumer's `ackWait` of 720 s, the nearest
configured number of the right order. Sampling the lane showed otherwise. With both replicas gone, delivery froze for
exactly the 113 s the pods were absent and resumed 5 s after they were ready: NATS sees the connection drop and
redelivers, and the ack timer is only for a subscriber that is connected and silent. The remedy proposed for the timer
would have fixed a case that already worked.

One more column in the same sample settles it: `num_redelivered` at zero while delivery is stalled means the timer never
fired. In the same way `ack_floor` holds two fields: `consumer_seq` counts deliveries and `stream_seq` names a position,
and only the second says whether work is held.
