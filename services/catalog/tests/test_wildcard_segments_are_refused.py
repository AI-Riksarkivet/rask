"""The builder of a vended credential's policy refuses a table prefix that holds IAM policy syntax.

`*` and `?` are wildcards there, so a prefix `foo*` would also grant `foobar`, and IAM substitutes a variable for `${`.
The doors let no such location in, so this is the last check before the credential.
"""

import pytest

from catalog.core.vending import build_session_policy


def test_policy_builder_refuses_a_prefix_holding_iam_policy_syntax() -> None:
    with pytest.raises(ValueError, match=r"[*?]"):
        build_session_policy("b", "ns/foo*", "read")

    with pytest.raises(ValueError, match=r"[*?]"):
        build_session_policy("b", "ns/bar?", "write")

    with pytest.raises(ValueError, match=r"IAM policy syntax \['\$\{'\]"):
        build_session_policy("b", "ns/baz${aws:username}", "read")
