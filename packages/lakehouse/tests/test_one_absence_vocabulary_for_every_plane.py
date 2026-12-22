"""Whether a pylance error says that a table is absent, or only that it could not be looked for.

"not found" proves nothing, since pylance puts the HTTP status line (`404 Not Found`) in its store errors, and "does not
exist" is in S3's body for a missing bucket.
"""

import pytest

from lakehouse.lancekit.absence import reads_as_absent


#: pylance 11.0.0's own wording, taken from a stub S3 endpoint.
_S3 = (
    "LanceError(IO): Generic S3 error: Error performing list request: Error performing GET "
    "http://s/b?list-type=2&prefix=live-table%2F_versions%2F in 787.404µs - Server returned non-2xx "
    'status code: {status}: <?xml version="1.0" encoding="UTF-8"?><Error><Code>{code}</Code>'
    "<Message>{message}</Message></Error>, /rust/lance-io/src/object_store.rs:1018:92"
)

ABSENT = [
    pytest.param(
        "Dataset at path b/t was not found: Not found: b/t/_versions, /rust/lance-table/src/io/commit.rs:660:2",
        id="the dataset was never written",
    ),
    pytest.param(
        "Dataset at path /tmp/x.lance version 999 was not found: manifest was not found",
        id="the version is absent (pre-transaction-file history, or GC'd)",
    ),
    pytest.param("No such file or directory (os error 2)", id="a local path that is not there"),
    pytest.param(
        "Append mode must already exist unless create_dataset is true",
        id="an append whose base was never committed",
    ),
]

UNREADABLE = [
    pytest.param(
        _S3.format(status="404 Not Found", code="NoSuchBucket", message="The specified bucket does not exist"),
        id="404 NoSuchBucket — the warehouse bucket is gone, the table is NOT proven absent",
    ),
    pytest.param("some wording no marker anticipated", id="an unrecognized failure fails CLOSED"),
]


@pytest.mark.parametrize("message", ABSENT)
def test_a_message_that_proves_the_target_is_gone_reads_as_absent(message: str) -> None:
    assert reads_as_absent(OSError(message)), f"{message!r} proves absence and was not recognized"


@pytest.mark.parametrize("message", UNREADABLE)
def test_a_message_that_proves_only_that_we_could_not_look_does_not(message: str) -> None:
    assert not reads_as_absent(ValueError(message)), f"{message!r} does not prove absence and was read as absent"


def test_FileNotFoundError_is_definitive_whatever_it_says() -> None:
    assert reads_as_absent(FileNotFoundError("anything at all"))
