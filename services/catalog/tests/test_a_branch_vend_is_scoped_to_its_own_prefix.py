"""A branch-scoped credential changes the branch's own files and only reads main.

A branch's files live under `<table>/tree/<branch>/`, so its name is part of the vended prefix and is checked as a path.
"""

import json

import pytest
from lance_namespace import InvalidInputError
from moto.iam.access_control import IAMPolicy, PermissionResult

from catalog.core.vending import build_session_policy


BUCKET = "acme-bucket"
PREFIX = "3c099c25_acme-silver$features"


#: Without the `$`: moto's evaluator turns a Resource into a regex without escaping it, so the `$` in
#: PREFIX would read as an end anchor and deny everything.
EVALUATED_PREFIX = "3c099c25_acme-silver"


def _may_delete(policy: dict[str, object], key: str) -> bool:
    """Whether `policy` allows deleting `key`, by moto's IAM policy engine."""
    verdict = IAMPolicy(json.dumps(policy)).is_action_permitted("s3:DeleteObject", f"arn:aws:s3:::{BUCKET}/{EVALUATED_PREFIX}/{key}")
    return verdict == PermissionResult.PERMITTED


@pytest.mark.parametrize(
    ("key", "allowed"),
    [
        pytest.param("tree/a/_versions/1.manifest", True, id="own-manifest"),
        pytest.param("tree/a/data/frag.lance", True, id="own-data"),
        pytest.param("_versions/9.manifest", False, id="main"),
        # Branch `a/b` lays its files inside `tree/a/`, so a grant on `tree/a/*` would reach them.
        pytest.param("tree/a/b/_versions/1.manifest", False, id="nested-branch"),
    ],
)
def test_a_branch_maintain_may_delete_only_that_branchs_own_files(key: str, allowed: bool) -> None:
    """The maintain tier names the branch's file directories, where a cleanup deletes."""
    policy = build_session_policy(BUCKET, EVALUATED_PREFIX, "maintain", branch="a")

    assert _may_delete(policy, key) is allowed


def test_a_branch_name_that_climbs_out_is_refused_as_a_client_error() -> None:
    """A name with `..` would leave the table's own scope. The branch is caller input, so the error is the typed one (400); a
    bare `ValueError` would answer 500."""
    with pytest.raises(InvalidInputError, match="may not traverse"):
        build_session_policy(BUCKET, PREFIX, "write", branch="../../other-table")


@pytest.mark.parametrize("branch", [pytest.param("feat*", id="a-wildcard"), pytest.param("feat${aws:username}", id="a-policy-variable")])
def test_a_branch_name_carrying_an_iam_metachar_is_refused_as_a_client_error(branch: str) -> None:
    """A `*` in a policy resource widens the grant, and a `${` opens a policy variable IAM substitutes."""
    with pytest.raises(InvalidInputError):
        build_session_policy(BUCKET, PREFIX, "write", branch=branch)


def test_a_branch_read_is_granted_what_a_table_read_is() -> None:
    """A read already covers the whole table; a branch statement on top would let a reader delete the branch's files."""
    assert build_session_policy(BUCKET, PREFIX, "read", branch="feature-a") == build_session_policy(BUCKET, PREFIX, "read")
