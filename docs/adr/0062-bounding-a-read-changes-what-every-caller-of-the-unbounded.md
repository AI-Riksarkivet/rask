# 0062. Bounding a read changes what every caller of the unbounded contract MEANS (2026-09-07)

**Status:** accepted.

**Decision.** A bound on a read is a contract change, not a performance change. "Every row" and "the newest N rows" answer
different questions, and code written against the first does not fail against the second: it answers a smaller question
without saying so. Before bounding a read, find every caller and ask what it does with completeness.

**Why.** A run listing that had grown to 5,122 rows was bounded to its newest page, and two callers went wrong rather than
slow. One scanned the list to ask whether a run existed, and reported an older run as absent. The other counted what a
job had consumed, and published a confident number from a short answer. No test failed.

**The fix is usually not pagination at the caller.** Both callers were asking a point question of a list. A caller that
scans a list for one thing describes a query the API is missing, so the API gains it.
