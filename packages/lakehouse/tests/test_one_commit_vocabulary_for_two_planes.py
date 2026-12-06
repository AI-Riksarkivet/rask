"""The five outcomes a failed Lance commit can have, and the ORDER they must be tested in.

Each service answers a failed commit in its own error type, so the services share the VERDICT rather
than a classifier, and this pins what the verdict means.

THE ORDERING IS THE LOAD-BEARING PART. Lance's retryable and incompatible messages both contain the
word `concurrent`, so a flat set of markers answers the dangerous one with the safe one's remedy.
"""

import pytest
from lance.commit import CommitConflictError

from lakehouse.lancekit.commit_verdict import CommitVerdict, classify_commit_failure, is_retryable_conflict


#: Real message shapes, not invented ones: the retryable text is what six concurrent `add_columns`
#: produced on this estate 2026-09-07, and the rest are the phrases each marker set was derived from.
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
    """pylance 13.0.0 raises ``lance.commit.CommitConflictError`` from ``add_columns`` and ``LanceDataset.commit``, its
    ``retryable`` saying which conflict it lost (measured): that answer stands when Lance words the message otherwise, in
    the verdict and in the retry judgement the catalog's commit loop asks (``is_retryable_conflict``)."""
    assert (classify_commit_failure(failure), is_retryable_conflict(failure)) == (expected, expected is CommitVerdict.RETRYABLE_CONFLICT)


def test_incompatible_beats_the_bare_word_concurrent() -> None:
    """The defect this module was extracted to make unrepeatable.

    An incompatible transaction means the table was REPLACED underneath the writer, so the delta
    describes rows that no longer belong and re-sending it corrupts the table. Its message mentions
    concurrency, so a classifier testing the generic conflict markers first answers it "re-read and
    re-send" — which is exactly what `translate_commit_conflict` did until 2026-09-08.
    """
    both = OSError("commit conflict: incompatible transaction, preempted by concurrent transaction")
    assert classify_commit_failure(both) is CommitVerdict.INCOMPATIBLE, (
        "a message carrying BOTH vocabularies was read as retryable — the caller is being told to do the one thing that corrupts the table"
    )
