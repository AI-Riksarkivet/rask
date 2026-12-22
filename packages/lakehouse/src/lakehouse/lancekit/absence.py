"""Telling a Lance dataset that is not there from one that could not be read.

Lance gives most failures as a bare `ValueError` or `OSError`, so the message is matched. The list of phrases is short
because a caller treats an absent table as one nobody wrote: a wrong answer can overwrite data, while an unknown phrase
only costs a refusal.
"""

__all__ = ["reads_as_absent"]

#: Lance's own wordings for an absence (pylance 11.0.0; "object at location" is from 9.0.0).
#:
#: Do not add "not found" or "does not exist": a missing bucket's 404 has both, and so does a table whose data file was
#: deleted. "no such file" needs its spaces, or it would match S3's `NoSuchBucket`.
_ABSENCE_MARKERS = ("was not found", "manifest was not found", "no such file", "must already exist unless", "object at location")


def reads_as_absent(exc: BaseException) -> bool:
    """Whether this failure proves that the Lance dataset or version is not there. `False` means it is not known."""
    if isinstance(exc, FileNotFoundError):
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _ABSENCE_MARKERS)
