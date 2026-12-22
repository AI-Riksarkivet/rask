"""The count of the events a service's lane did not get onto the bus, by reason."""

from typing import Literal

from opentelemetry import metrics


#: Why an event was withheld before its row: no signature could be made for it (`unsigned`), or the catalog could derive
#: no run id for its announcement (`derive`) or build none (`unbuilt`).
type Withheld = Literal["unsigned", "derive", "unbuilt"]


class Undelivered:
    """The counter `<service>.<lane>_emit.failed`.

    `publishes` says the lane publishes its events itself as well as writing their rows. Only such a lane counts failed
    publishes and carries the `staged` attribute, which says whether a row still holds the event.
    """

    def __init__(self, service: str, lane: str, *, description: str, withheld: tuple[Withheld, ...] = ("unsigned",), publishes: bool) -> None:
        self._service = service
        self._publishes = publishes
        self._counter = metrics.get_meter(f"lance.{service}").create_counter(f"{service}.{lane}_emit.failed", unit="{event}", description=description)
        # An alert reads the counter's increase, so a series that first appears at 1 would hide the first failure.
        series = (*((reason, False) for reason in withheld), ("no_row", False))
        if publishes:
            series = (("publish", True), ("publish", False), *series)
        for reason, staged in series:
            self._counter.add(0, self._attributes(reason, staged=staged))

    def unpublished(self, *, staged: bool) -> None:
        """Count an event whose publish the bus refused or did not answer, and whether a row holds it.

        Raises:
            ValueError: The lane publishes nothing.
        """
        if not self._publishes:
            raise ValueError("a lane that only writes rows publishes nothing")
        self._counter.add(1, self._attributes("publish", staged=staged))

    def unowed(self) -> None:
        """Count an event whose row could not be written, whether or not its publish went out."""
        self._counter.add(1, self._attributes("no_row", staged=False))

    def withheld(self, reason: Withheld) -> None:
        """Count an event withheld before its row, which nothing holds."""
        self._counter.add(1, self._attributes(reason, staged=False))

    def _attributes(self, reason: str, *, staged: bool) -> dict[str, str]:
        if not self._publishes:
            return {f"lance.{self._service}.reason": reason}
        return {f"lance.{self._service}.reason": reason, f"lance.{self._service}.staged": "true" if staged else "false"}


__all__ = ["Undelivered", "Withheld"]
