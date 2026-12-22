"""What a failed Lance commit means, read from the error Lance raised: whether it may be sent again, above all."""

import pytest
from lance.commit import CommitConflictError

from lakehouse.lancekit.commit_verdict import CommitVerdict, classify_commit_failure, is_retryable_conflict


#: The retryable text is Lance's own, from `add_columns` calls that ran at once; the others hold the phrases looked for.
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Retryable commit conflict for version 2: this Merge transaction was preempted by concurrent transaction", CommitVerdict.RETRYABLE_CONFLICT),
        ("Commit failed: incompatible transaction — a concurrent Overwrite replaced the table", CommitVerdict.INCOMPATIBLE),
        ("Append with different schema: `s` should have type string but type was int64", CommitVerdict.CLIENT_ERROR),
        ("Dataset must already exist unless mode is create", CommitVerdict.NO_BASE),
        ("connection reset by peer", CommitVerdict.STORE_UNAVAILABLE),
        (
            "Wrapped error: Commit result for version 4 is unknown: the commit may or may not have been applied; check the table "
            "state before retrying: commit reported a conflict but the manifest at the target version could not be read back",
            CommitVerdict.OUTCOME_UNKNOWN,
        ),
    ],
)
def test_each_outcome_is_named_from_the_message_lance_actually_sends(message: str, expected: CommitVerdict) -> None:
    assert classify_commit_failure(OSError(message)) is expected, f"{message!r} classified wrongly"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        pytest.param(CommitConflictError("the table moved on", retryable=True), CommitVerdict.RETRYABLE_CONFLICT, id="retryable-in-other-words"),
        pytest.param(
            CommitConflictError("Retryable commit conflict: preempted by concurrent transaction", retryable=False),
            CommitVerdict.INCOMPATIBLE,
            id="incompatible-whatever-it-says",
        ),
    ],
)
def test_a_conflict_lance_raises_typed_is_judged_by_its_type_and_not_its_message(failure: CommitConflictError, expected: CommitVerdict) -> None:
    """pylance raises `CommitConflictError` from `add_columns` and `LanceDataset.commit`, and its `retryable` holds
    whatever the message says."""
    assert (classify_commit_failure(failure), is_retryable_conflict(failure)) == (expected, expected is CommitVerdict.RETRYABLE_CONFLICT)


def test_incompatible_beats_the_bare_word_concurrent() -> None:
    """An incompatible commit was planned against a table since replaced, and sending it again would corrupt the new one.

    Lance's message for it says "concurrent" too, as the message of a conflict that may be retried does.
    """
    both = OSError("commit conflict: incompatible transaction, preempted by concurrent transaction")
    assert classify_commit_failure(both) is CommitVerdict.INCOMPATIBLE, (
        "a message carrying BOTH vocabularies was read as retryable — the caller is being told to do the one thing that corrupts the table"
    )
