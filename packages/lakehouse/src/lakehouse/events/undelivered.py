"""What a service counts of the events one of its lanes did not get onto the bus.

Every lane of every service counts on ``<service>.<lane>_emit.failed``, by why (``lance.<service>.reason``). Every lane
writes its events as rows of ``rask.events_owed`` for the catalog's relay to publish (ADR 0230 §7), and counts each
event whose row could not be written (``no_row``) or that was withheld before it (``unsigned``: no signature could be
made for it; ``derive``, ``unbuilt``: the catalog could build no announcement). The catalog's lanes also publish each
event once their transaction commits, and count a publish the bus did not take by whether a row holds the event for the
relay (``lance.<service>.staged``). Maintenance publishes nothing (its role may only insert a row), so its counter
carries no ``publish`` reason and no ``staged`` attribute: one that could only ever say ``false`` would tell an alert
nothing.
"""

from typing import Literal

from opentelemetry import metrics


#: Why an event was withheld before its row: no signature could be made for it (`unsigned`), or the catalog could derive
#: no run id for its announcement (`derive`) or build none (`unbuilt`).
type Withheld = Literal["unsigned", "derive", "unbuilt"]


class Undelivered:
    """``<service>.<lane>_emit.failed``: one service's count of one lane's events that did not reach the bus.

    Built with the emitter that counts on it, so a meter provider a test installs before building the emitter reads it.
    ``publishes`` is a lane that publishes its events itself as well as writing their rows.
    """

    def __init__(self, service: str, lane: str, *, description: str, withheld: tuple[Withheld, ...] = ("unsigned",), publishes: bool) -> None:
        self._service = service
        self._publishes = publishes
        self._counter = metrics.get_meter(f"lance.{service}").create_counter(f"{service}.{lane}_emit.failed", unit="{event}", description=description)
        # Every series at 0 from the start: one born at its first failure has no 0 before it, so an alert reading the
        # counter's increase would miss that failure.
        series = (*((reason, False) for reason in withheld), ("no_row", False))
        if publishes:
            series = (("publish", True), ("publish", False), *series)
        for reason, staged in series:
            self._counter.add(0, self._attributes(reason, staged=staged))

    def unpublished(self, *, staged: bool) -> None:
        """Count an event whose publish the bus refused or did not answer, and whether a row holds it.

        Raises:
            ValueError: on a lane that publishes nothing.
        """
        if not self._publishes:
            raise ValueError("a lane that only writes rows publishes nothing")
        self._counter.add(1, self._attributes("publish", staged=staged))

    def unowed(self) -> None:
        """Count an event whose row could not be written, so no relay holds it, whether or not its publish went out."""
        self._counter.add(1, self._attributes("no_row", staged=False))

    def withheld(self, reason: Withheld) -> None:
        """Count an event withheld before its row, which nothing holds."""
        self._counter.add(1, self._attributes(reason, staged=False))

    def _attributes(self, reason: str, *, staged: bool) -> dict[str, str]:
        if not self._publishes:
            return {f"lance.{self._service}.reason": reason}
        return {f"lance.{self._service}.reason": reason, f"lance.{self._service}.staged": "true" if staged else "false"}


__all__ = ["Undelivered", "Withheld"]
