"""The session policy and the session name of a vended credential."""

import hashlib
import re
from typing import Any

import pytest

from catalog.core import vending
from catalog.core.vending import build_session_policy, split_s3_location


def test_split_s3_location() -> None:
    assert split_s3_location("s3://bucket/a/b/c") == ("bucket", "a/b/c")
    assert split_s3_location("s3://bucket") == ("bucket", "")
    with pytest.raises(ValueError):
        split_s3_location("/no/bucket")


def test_build_session_policy_root_prefix() -> None:
    pol: Any = build_session_policy("bkt", "", "read")
    assert pol["Statement"][1]["Resource"] == "arn:aws:s3:::bkt/*"
    assert pol["Statement"][0]["Condition"]["StringLike"]["s3:prefix"] == ["*"]


def test_a_declared_base_is_granted_read_even_at_the_maintain_tier() -> None:
    """A table reads the rows it holds through a base, but does not own the base, so no tier may write there.

    The base lies outside the table's prefix and is in the allowlist. Otherwise the policy would drop it.
    """
    policy: Any = build_session_policy("bkt", "tables/db1$users", "maintain", bases=("s3://bkt/shared/src.lance",), sanctioned_bases=("s3://bkt/shared",))
    objects = [st for st in policy["Statement"] if st["Action"] != ["s3:ListBucket"]]

    table = next(st for st in objects if "tables/db1$users" in st["Resource"])
    base = next(st for st in objects if "shared/src.lance" in st["Resource"])

    assert table["Action"] == ["s3:GetObject", "s3:DeleteObject"], "the table's own prefix keeps its maintain tier"
    assert base["Action"] == ["s3:GetObject"], f"a base must be readable and never writable: {base['Action']}"


@pytest.mark.parametrize(
    ("one", "other"),
    [
        pytest.param("corp~a:b", "corp~a/b", id="two-subjects-differing-in-a-character-the-store-refuses"),
        pytest.param("a:b", "a-b-" + hashlib.sha256(b"a:b").hexdigest()[:8], id="a-subject-spelled-as-another-subjects-name"),
        pytest.param(
            "kubernetes~system:serviceaccount:" + "n" * 40 + ":reader",
            "kubernetes~system:serviceaccount:" + "n" * 40 + ":writer",
            id="two-subjects-alike-for-64-characters",
        ),
    ],
)
def test_two_subjects_are_never_vended_under_one_session_name(one: str, other: str) -> None:
    """The store's own log attributes a vended session by its name."""
    names = {vending.role_session_name(one), vending.role_session_name(other)}

    assert len(names) == 2
    assert all(2 <= len(name) <= 64 and re.fullmatch(r"[A-Za-z0-9_+=,.@-]+", name) for name in names)
