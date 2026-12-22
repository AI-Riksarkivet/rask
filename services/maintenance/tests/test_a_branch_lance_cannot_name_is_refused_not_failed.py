"""A branch left on the store under a name Lance does not accept can never be maintained.

It is counted as refused under a gate of its own, `invalid_ref`, which clears when somebody deletes the branch's directory.
Counted as an error, it would be a failure on every pass that no retry can clear.
"""

import pytest

from maintenance.services.expiry import classify_maintain_failure


@pytest.mark.parametrize(
    ("message", "gate"),
    [
        pytest.param(
            "Ref is invalid: Branch segment 'has space' contains invalid characters. Only alphanumeric, '.', '-', '_' are allowed.",
            "invalid_ref",
            id="a-name-lance-cannot-parse",
        ),
        # A fault filed as a refusal would be counted as declined, and no failed pass would be reported.
        pytest.param("Commit conflict for version 42", None, id="a-fault"),
    ],
)
def test_only_an_invalid_ref_name_is_a_refusal(message: str, gate: str | None) -> None:
    assert classify_maintain_failure(message) == gate
