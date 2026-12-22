"""A project id the catalog would never create is refused wherever an id is put into a path or a lineage name.

An id is 3 to 63 lower-case letters, digits and hyphens, with no hyphen at either end.
"""

import pytest

from lakehouse.naming import is_safe_project


_UNMINTABLE = [
    pytest.param("ACME", id="uppercase"),
    pytest.param("acme_bronze", id="underscore"),
    pytest.param("a", id="one-character"),
    pytest.param("ab", id="two-chars-below-the-floor"),
    pytest.param("acme-", id="trailing-hyphen"),
    pytest.param("acme\n", id="trailing-newline"),
]


@pytest.mark.parametrize("value", _UNMINTABLE)
def test_an_id_the_catalog_could_not_mint_is_not_consumed(value: str) -> None:
    assert is_safe_project(value) is False


@pytest.mark.parametrize("value", ["acme-bronze", "a" * 63])
def test_a_real_registered_id_still_passes(value: str) -> None:
    assert is_safe_project(value) is True
