"""A pass that only reads is refused by a table's reader flags alone; compaction and cleanup are refused by either field.

Lance's format has a reader check `reader_feature_flags` and a writer `writer_feature_flags`, and some flags are set in the
writer's field only (`lance_docs/lance/format/table/versioning.md`, Current Feature Flags).
"""

from lakehouse.lancekit import features


#: A flag this code does not support (Lance's FLAG_DISABLE_TRANSACTION_FILE).
UNKNOWN_BIT = 32


def test_a_reader_ignores_a_writer_only_bit_it_does_not_know() -> None:
    assert features.describe_read_unsupported_flags(0) is None, "a flagless dataset was refused"
    assert features.describe_read_unsupported_flags(features.FLAG_DELETION_FILES) is None, "a known reader bit was refused"

    assert features.unsupported_read_flags(reader=0, writer=UNKNOWN_BIT) is None, (
        "a read-only pass refused a dataset over a bit that appears only in writer_feature_flags — the spec's own table says a reader need not understand one"
    )


def test_a_reader_still_refuses_an_unknown_bit_in_its_own_field() -> None:
    """The orphan scan over a layout it cannot enumerate would name live files as garbage."""
    reason = features.describe_read_unsupported_flags(UNKNOWN_BIT)
    assert reason is not None, "an unknown READER bit was accepted — the scan would enumerate a layout it cannot read"
    assert str(UNKNOWN_BIT) in reason, f"the refusal does not name the offending bit: {reason}"


def test_the_write_gates_still_ask_both_fields() -> None:
    assert features.describe_gc_unsupported_flags(0, UNKNOWN_BIT) is not None, (
        "GC accepted a dataset over an unknown WRITER bit — GC deletes files, so it is a write and must refuse"
    )
    assert features.describe_gc_unsupported_flags(UNKNOWN_BIT, 0) is not None, "GC accepted an unknown READER bit"
    assert features.describe_compaction_unsupported_flags(0, UNKNOWN_BIT, None) is not None, (
        "compaction accepted a dataset over an unknown WRITER bit — compaction rewrites data"
    )
