"""Loopback ports for the servers a test starts."""

import socket
from contextlib import ExitStack


def free_ports(count: int) -> list[int]:
    """`count` distinct loopback ports nothing listens on; another process may take one before the caller binds it.

    Every probe stays bound until all are chosen, or the kernel may hand out one port twice.
    """
    with ExitStack() as stack:
        probes = [stack.enter_context(socket.socket()) for _ in range(count)]
        for probe in probes:
            probe.bind(("127.0.0.1", 0))
        return [int(probe.getsockname()[1]) for probe in probes]
