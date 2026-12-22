# 0092. restore serves its branch, and the branch gate drives the doors (LH-272, 2026-10-05)

**Status:** accepted.

**Decision.** `POST /v1/table/{id}/restore` serves `branch`. The door opens the named ref first, so a missing branch answers
22 and a version the branch lacks answers 11, where the upstream operation answers 4 with a storage path. Main keeps its
version. The index doors do not serve a branch and refuse one 406.

**Every door that hands a request to the upstream operation decides its `branch`**: it serves the ref or refuses it. The
upstream `dir` implementation ignores the field on many operations and answers from main with a 200. The rule is held by
driving each such door with a branch the table lacks. Searching the source for the call is not enough: `restore` made it
through a thread helper and escaped that search.

**Cost.** A door added later is covered once it is added to that test's list; no structural check finds it.
