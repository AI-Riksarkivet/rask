"""A vended credential reads a base the manifest declares only inside the table's own scope or beneath a sanctioned base.

The manifest is not trusted: a writer on one table could declare a base at another tenant's prefix and read it with their
next credential. Such a base is dropped and the vend still answers, so a poisoned manifest cannot make a table unvendable.
"""

import pytest

from catalog.core.vending import ReclaimScope, build_session_policy


BUCKET = "lakehouse"
PREFIX = "acme-wh/mine$t"
SANCTIONED = ("s3://data-bases/acme",)


def _statements(policy: dict[str, object]) -> list[dict[str, object]]:
    statements = policy["Statement"]
    assert isinstance(statements, list), "an STS policy must carry a Statement list"
    return [statement for statement in statements if isinstance(statement, dict)]


def _base_resources(*bases: str, sanctioned: tuple[str, ...] = SANCTIONED) -> list[str]:
    policy = build_session_policy(BUCKET, PREFIX, "read", bases=bases, sanctioned_bases=sanctioned)
    return [str(s.get("Resource")) for s in _statements(policy) if str(s["Sid"]).startswith("BaseObjects")]


@pytest.mark.parametrize(
    "base",
    [
        pytest.param(f"s3://{BUCKET}/{PREFIX}/tree/work", id="branch-under-the-table-root"),
        pytest.param(f"s3://{BUCKET}/{PREFIX}", id="the-table-root-itself"),
    ],
)
def test_a_base_inside_the_tables_own_scope_is_still_granted(base: str) -> None:
    """A branch declares its table's root as a base, which the credential already reaches."""
    assert _base_resources(base) == [f"arn:aws:s3:::{base.removeprefix('s3://')}/*"]


@pytest.mark.parametrize(
    "base",
    [
        pytest.param(f"s3://{BUCKET}/{PREFIX}-evil/data", id="sibling-prefix-near-miss"),
        pytest.param(f"s3://{BUCKET}-evil/{PREFIX}", id="sibling-bucket-near-miss"),
        pytest.param("s3://data-bases/acme-evil", id="near-miss-on-a-sanctioned-prefix"),
    ],
)
def test_a_base_outside_the_scope_and_the_sanction_is_dropped(base: str) -> None:
    """Containment is checked against `<base>/`: the near misses would pass a bare prefix test."""
    assert _base_resources(base) == []


@pytest.mark.parametrize("base", ["s3://lakehouse", "s3://other-bucket//"])
def test_a_base_at_a_bucket_root_is_refused(base: str) -> None:
    """Granting one would widen the table's credential to the whole bucket. No real base is a bucket root, so it is refused
    where other foreign bases are dropped."""
    with pytest.raises(ValueError):
        build_session_policy(BUCKET, PREFIX, "read", bases=(base,))


def test_a_purge_of_a_whole_bucket_is_refused() -> None:
    """Its credential deletes, so it would take every table in the bucket."""
    with pytest.raises(ValueError, match="names a whole bucket"):
        ReclaimScope(location=f"s3://{BUCKET}").policy()


def test_a_tables_directory_beneath_a_sanctioned_base_is_granted_and_the_base_itself_is_not() -> None:
    """The sanctioned base itself is the prefix of every table that keeps data there."""
    assert _base_resources("s3://data-bases/acme/part-0") == ["arn:aws:s3:::data-bases/acme/part-0/*"]
    assert _base_resources("s3://data-bases/acme") == []


def test_the_dropped_base_does_not_renumber_the_ones_that_survive() -> None:
    """A `BaseObjects1` with no `BaseObjects0` would read as a missing statement."""
    resources = _base_resources("s3://other-bucket/nope", "s3://data-bases/acme/t-1")
    assert resources == ["arn:aws:s3:::data-bases/acme/t-1/*"]
    policy = build_session_policy(BUCKET, PREFIX, "read", bases=("s3://other-bucket/nope", "s3://data-bases/acme/t-1"), sanctioned_bases=SANCTIONED)
    base_sids = sorted(str(s["Sid"]) for s in _statements(policy) if "Base" in str(s["Sid"]))
    assert base_sids == ["BaseObjects0", "ListBase0"], f"surviving bases must be numbered from zero, got {base_sids}"
