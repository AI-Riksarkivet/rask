# 0076. Code with no production caller is deleted with the tests that kept it green (owner, 2026-09-25)

**Status:** accepted.

**Decision.** A function whose only callers are its own tests is deleted together with those tests, with no compatibility
shim.

**Why.** Its tests make it read as covered while nothing in the estate runs it. The production path beside it can then
break unseen: with the dry run inverted in the repair pass production uses, every maintenance test still passed, because
the tests drove a synchronous twin nothing else called.

**Before deleting,** find the caller by reading the doors as well as searching the name, since one function listed for
deletion turned out to be what refused a bad declaration. A measurement or a behaviour only the deleted test covered
moves to the production path or to where the fact is recorded.
