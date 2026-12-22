"""Main is one ref whether it is spelled `None`, as Lance records it, or `"main"`, as a request may name it."""

import pytest

from catalog.core.version_retention import recorded_branch


@pytest.mark.parametrize(("spelled", "recorded"), [(None, None), ("main", None), ("work", "work")])
def test_a_ref_is_recorded_as_lance_records_it(spelled: str | None, recorded: str | None) -> None:
    assert recorded_branch(spelled) == recorded


@pytest.mark.parametrize("wrong", [b"main"])
def test_a_ref_that_is_neither_a_str_nor_None_is_a_TypeError(wrong: object) -> None:
    with pytest.raises(TypeError, match="str or None"):
        recorded_branch(wrong)
