"""The refusal of a guard whose read of the object store failed."""

from lance_namespace import InternalError, ServiceUnavailableError

from lakehouse.storage.outage import reads_as_store_outage


__all__ = ["store_refusal"]


def store_refusal(exc: BaseException, *, reading: str, so: str) -> ServiceUnavailableError | InternalError:
    """The error to raise when `reading` failed with `exc`, saying what was therefore not done (`so`).

    A store that did not answer is a 503, which a retry may clear. Any other failure is a 500: the store answered, and what
    it holds stays unreadable until something is written.
    """
    if reads_as_store_outage(exc):
        return ServiceUnavailableError(f"the object store did not answer {reading}, so {so}")
    return InternalError(f"{reading} failed, so {so}")
