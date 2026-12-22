"""A multi-base table is refused a direct credential only for bases the session policy cannot cover.

A base is covered inside the table's own location or on the operator's allowlist. Otherwise a direct client could not reach
it, and the vend door answers `server_mediated`.
"""

from catalog.core.vending import unsanctioned_bases


TABLE = "s3://acme-wh/9f3_acme$t"


def test_a_foreign_base_nobody_sanctioned_is_what_forces_the_fallback() -> None:
    missed = unsanctioned_bases(TABLE, [f"{TABLE}/tree/work", "s3://someone-elses-bucket/data"], sanctioned_bases=["s3://lance-catalog/models/"])

    assert missed == ("s3://someone-elses-bucket/data",), (
        f"the unsanctioned base was not singled out ({missed}) — the door would either proxy a table it "
        "could have vended directly, or direct-vend one whose bytes the policy cannot reach"
    )


def test_a_base_spelled_through_a_parent_segment_forces_the_fallback() -> None:
    """`<table>/../victim` starts with the table's prefix and names a sibling."""
    climbing = f"{TABLE}/../victim"

    assert unsanctioned_bases(TABLE, [climbing], sanctioned_bases=["s3://acme-wh/"]) == (climbing,)
