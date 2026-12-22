# 0057. A dependency revert that leaves the range open reverts nothing (2026-09-07)

**Status:** accepted.

**Decision.** Reverting a dependency bump moves the ceiling, not only the floor, and the reason is written beside the pin.
A range such as `>=0.11.0` still allows the version being reverted, so the next resolve takes it again.

`lance-namespace` and pylance move together. Either can be right on its own terms while the pair is broken:
lance-namespace 0.12.0 typed `MergeInsertIntoTableRequest.on` as a list while pylance 10.0.0 accepted only a string, and
`merge_insert` through the native path could not work for any value.

A dependency bump is judged by the suite that exercises the dependency. The catalog's service tests stayed green on that
broken pair, because they replace the layer that refused; the integration suite, which drives the real library, saw it.
