"""What a service counts of the events one of its lanes did not get onto the bus.

Every lane of every service counts on ``<service>.<lane>_emit.failed``, by why (``lance.<service>.reason``). A lane whose
events are rows of a database (the catalog's) also counts by whether a row holds the event for its relay to deliver
(``lance.<service>.staged``), and counts each event whose row could not be written (``no_row``), however its publish
went: that event has no relay behind it. A lane that sends each event once (maintenance's) has no row and no relay, so
every event it counts is lost, and it carries no ``staged`` attribute: one that could only ever say ``false`` would tell
an alert nothing. An event withheld before its publish (no signature could be made for it, or no run id derived) is
never staged.
"""

from typing import Literal

from opentelemetry import metrics


#: Why an event was withheld before its publish: no signature could be made for it (`unsigned`), or the catalog could
#: derive no run id for its announcement (`derive`).
type Withheld = Literal["unsigned", "derive", "unbuilt"]


class Undelivered:
    """``<service>.<lane>_emit.failed``: one service's count of one lane's events that did not reach the bus.

    Built with the emitter that counts on it, so a meter provider a test installs before building the emitter reads it.
    ``owed`` is a lane whose events are rows a relay delivers; any other lane sends each event once.
    """

    def __init__(self, service: str, lane: str, *, description: str, withheld: tuple[Withheld, ...] = ("unsigned",), owed: bool = False) -> None:
        self._service = service
        self._owed = owed
        self._counter = metrics.get_meter(f"lance.{service}").create_counter(f"{service}.{lane}_emit.failed", unit="{event}", description=description)
        # Every series at 0 from the start: one born at its first failure has no 0 before it, so an alert reading the
        # counter's increase would miss that failure.
        series = (
            (("publish", True), ("publish", False), *((reason, False) for reason in withheld), ("no_row", False))
            if owed
            else (
                ("publish", False),
                *((reason, False) for reason in withheld),
            )
        )
        for reason, staged in series:
            self._counter.add(0, self._attributes(reason, staged=staged))

    def unpublished(self, *, staged: bool = False) -> None:
        """Count an event whose publish the bus refused or did not answer, and, on an owed lane, whether a row holds it.

        Raises:
            ValueError: ``staged`` on a lane that sends each event once, where nothing can hold one.
        """
        if staged and not self._owed:
            raise ValueError("a lane that sends each event once holds none for a relay")
        self._counter.add(1, self._attributes("publish", staged=staged))

    def unowed(self) -> None:
        """Count an event whose row could not be written, so no relay holds it, whether or not its publish went out.

        Raises:
            ValueError: on a lane whose events are not rows.
        """
        if not self._owed:
            raise ValueError("a lane that sends each event once writes no row")
        self._counter.add(1, self._attributes("no_row", staged=False))

    def withheld(self, reason: Withheld) -> None:
        """Count an event withheld before its publish, which nothing holds."""
        self._counter.add(1, self._attributes(reason, staged=False))

    def _attributes(self, reason: str, *, staged: bool) -> dict[str, str]:
        if not self._owed:
            return {f"lance.{self._service}.reason": reason}
        return {f"lance.{self._service}.reason": reason, f"lance.{self._service}.staged": "true" if staged else "false"}


__all__ = ["Undelivered", "Withheld"]
