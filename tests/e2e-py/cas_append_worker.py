"""The append worker of the concurrent-append suite, in a module a spawned child can import.

pytest names a test module by a path the child cannot import (`tests.e2e-py.…`), so the worker lives here and the suite
puts this directory on `PYTHONPATH`. The suite spawns because Lance holds threads of its own, and a forked child can
deadlock.
"""


def append_rows(args: tuple[str, dict[str, str], int, int]) -> None:
    """Append `n` rows with ids from `start` to the dataset at `uri`; `args` is (uri, storage options, start, n)."""
    uri, so, start, n = args
    import lance as _lance
    import pyarrow as _pa

    _lance.write_dataset(_pa.table({"id": list(range(start, start + n))}), uri, mode="append", storage_options=so)
