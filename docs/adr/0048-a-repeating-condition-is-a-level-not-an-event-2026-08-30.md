# 0048. A repeating condition is a LEVEL, not an event (2026-08-30)

**Status:** accepted.

**Decision.** A condition that is continuously true and is found by asking is a level: publish it as a gauge and alert on
it with a `for:` clause. A condition that happens is an event: count it, or log it once at first sight.

A level that cannot be read publishes nothing. A gauge has no "unknown", so any sentinel becomes a number somebody reads,
and `0` in particular reports an outage as health.

**Why.** One timer logged one gap and one malformed row on every tick for ten hours, 1210 times each. Both diagnoses were
right and the repetition was the defect: it buried every other service's errors, and the counter had counted one gap
1210 times, so an alert on it measured how often the timer ran.
