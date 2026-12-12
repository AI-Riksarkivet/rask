"""A commit's or a lifecycle change's run id is derived, not stored: a finish, a retry or a replica after a deploy derives
it again and must reach the id the first announcement carried, or lineage records one change as two runs. The ids below
are what the derivation gives (version and variant bits set by hand), a commit's from its version and its transaction's
uuid, so a change to the derivation that moves any id fails here.

The pins hold from the release whose commit id first named the transaction's uuid on (docs/COMMIT-EVENTS.md § Run ids
across releases). The upgrade to that release is the one bound: a commit the previous release announced, and whose
record of announcement it lost, is announced again by the new release under the new derivation, so under a second id."""

from collections.abc import Callable

import pytest

from catalog.core.commit_ids import commit_run_id, lifecycle_run_id


KEY = b"k" * 32
#: The transaction uuid of the example transaction file in ``lance_docs/lance/format/table/layout.md``.
TRANSACTION = "550e8400-e29b-41d4-a716-446655440000"


@pytest.mark.parametrize(
    ("derived", "released"),
    [
        pytest.param(
            lambda: commit_run_id(KEY, table_uuid="t-1", branch=None, branch_identifier=None, version=7, transaction_uuid=TRANSACTION),
            "71d27591-c010-8b18-ad98-2575863e7a14",
            id="a-commit-on-main",
        ),
        pytest.param(
            lambda: commit_run_id(KEY, table_uuid="t-1", branch="work", branch_identifier="b-1", version=7, transaction_uuid=TRANSACTION),
            "b9ea6136-b2ba-8e08-b780-971d3ee7759c",
            id="a-commit-on-a-branch",
        ),
        pytest.param(
            lambda: lifecycle_run_id(KEY, table_uuid="t-1", operation="drop", announced_at="2026-11-25T00:00:00Z"),
            "4fef917e-c4e3-8f92-b304-13b60b906846",
            id="a-lifecycle-change",
        ),
    ],
)
def test_a_run_id_derives_to_the_id_the_released_catalog_announced(derived: Callable[[], str], released: str) -> None:
    assert derived() == released
