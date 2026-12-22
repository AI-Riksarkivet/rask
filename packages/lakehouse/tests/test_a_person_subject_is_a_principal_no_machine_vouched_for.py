"""A value can address a person only when it is a principal no machine identity vouched for.

Events carry such subjects for a notifier to tell; one that names a role, a team or a service reaches nobody.
"""

import pytest

from lakehouse.governed.principal import Principal
from lakehouse.governed.subjects import is_person_subject


# A name no identity provider vouches for, a service account, a Dex client, and an FGA user id in place of a subject.
_NOT_ADDRESSES = [
    "data_eng",
    "kubernetes~system:serviceaccount:default:rask-sa-catalog",
    "dex-client~rask-pipeline",
    "user:dex~alice",
]
_ADDRESSES = ["dex~alice"]


@pytest.mark.parametrize("value", _NOT_ADDRESSES)
def test_a_value_that_addresses_no_one_is_refused_by_the_shared_rule(value: str) -> None:
    assert not is_person_subject(value), f"{value!r} would be addressed as a person"


@pytest.mark.parametrize("value", _ADDRESSES)
def test_a_persons_subject_passes(value: str) -> None:
    assert is_person_subject(value), f"{value!r} is a person and was refused"


@pytest.mark.parametrize("subject", [pytest.param("", id="empty"), pytest.param("   ", id="only-spaces"), pytest.param("a\x00b", id="a-control-character")])
def test_a_subject_that_names_nobody_is_no_principal(subject: str) -> None:
    """Every grant is keyed by a principal, so a subject that tells nobody apart is refused whichever issuer vouched for it."""
    with pytest.raises(ValueError, match="a principal's subject"):
        Principal(idp_id="corp", subject=subject)
