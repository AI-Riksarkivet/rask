"""A loopback NATS server that signs every client in and keeps nothing.

A test uses it to end a real client's connection in a chosen way. What a broker does with a message or a grant needs the
nats-auth lane.
"""

import asyncio
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from tests.certificates import mint_ca, mint_server_certificate


_GREETING = b'INFO {"server_id":"x","version":"2.15.2","proto":1,"max_payload":1048576,"headers":true}\r\n'


def tls_of(directory: Path, name: str) -> tuple[ssl.SSLContext, bytes]:
    """A server's side of TLS under a new CA named `name`, and that CA's certificate as PEM."""
    ca = mint_ca(directory, name)
    mint_server_certificate(ca, directory, host="127.0.0.1")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / "server.crt", directory / "server.key")
    return context, ca.certificate_file.read_bytes()


class LoopbackBus:
    """The server's address, how it takes the next connection, and what its clients did.

    Attributes:
        tls: What the next connection's handshake is answered with. With `None` the server greets in the clear.
        taken: How many connections the server accepted.
        signed_in: How many times a client sent its token.
        received: Everything the clients sent, as read past any encryption.
        answering: While it is clear, the server answers no ping, so a client that signs in is kept waiting.
    """

    def __init__(self, tls: ssl.SSLContext | None) -> None:
        self.tls = tls
        self.taken = 0
        self.signed_in = 0
        self.received = bytearray()
        self.answering = asyncio.Event()
        self.answering.set()
        self.port = 0
        self._held: set[asyncio.StreamWriter] = set()

    @property
    def url(self) -> str:
        return f"tls://127.0.0.1:{self.port}"

    def cut(self) -> None:
        """Close every connection held."""
        for writer in self._held:
            writer.close()

    def refuse(self, reason: str) -> None:
        """Send every client the protocol error `reason`, which ends its session."""
        for writer in self._held:
            writer.write(f"-ERR '{reason}'\r\n".encode())

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.taken += 1
        self._held.add(writer)
        try:
            with suppress(OSError):
                if self.tls is not None:
                    await writer.start_tls(self.tls)
                writer.write(_GREETING)
                while chunk := await reader.read(4096):
                    self.received.extend(chunk)
                    self.signed_in += chunk.count(b"CONNECT {")
                    await self.answering.wait()
                    writer.write(b"PONG\r\n" * chunk.count(b"PING\r\n"))
        finally:
            self._held.discard(writer)
            writer.close()


@asynccontextmanager
async def loopback_bus(tls: ssl.SSLContext | None) -> AsyncGenerator[LoopbackBus]:
    """A `LoopbackBus` that serves until the block ends."""
    bus = LoopbackBus(tls)
    server = await asyncio.start_server(bus.serve, "127.0.0.1", 0)
    bus.port = server.sockets[0].getsockname()[1]
    try:
        yield bus
    finally:
        server.close()
        bus.answering.set()
        bus.cut()
