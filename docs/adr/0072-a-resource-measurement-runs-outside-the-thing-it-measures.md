# 0072. A resource measurement runs OUTSIDE the thing it measures (2026-09-21)

**Status:** accepted.

**Decision.** A measurement of memory, file descriptors, connections or disk runs outside its target: in a separate pod or
a local process, or in the pod only when the probe's own cost is known to be negligible against the limit. Opening a
dataset or reading a counter is fine. Driving the workload at scale is not.

**Why.** A process started with `kubectl exec` shares the container's cgroup, so it counts against the limit and in every
reading. A reproduction run that way took a pod under study from 254 Mi to 438 Mi of a 512 Mi limit, all of it the
probe's own footprint and indistinguishable from a leak. Had it reached the limit, the restart would have reset the
counter being studied.

Stopping the local `kubectl` does not stop the remote process. Find it in the pod and end it by pid.
