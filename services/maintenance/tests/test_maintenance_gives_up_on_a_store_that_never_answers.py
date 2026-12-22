"""With Lance's own defaults, one open against a store that stopped answering lasts more than five minutes.

Maintenance sets shorter timeouts, so the pass fails and is tried again later. Lance silently ignores an option it does
not know, such as `request_timeout`, so the test times a real open.
"""

import socket
import threading
from collections.abc import Iterator

import lance
import pytest
from pydantic import SecretStr

from maintenance.core.config import MaintenanceSettings


#: The most an open may take. Lance sends a failed listing six times per open, so it takes a few times the bounds below.
_DEADLINE_S = 20.0


@pytest.fixture
def silent_store() -> Iterator[str]:
    """A store's address that accepts every connection and answers nothing on it."""
    listener = socket.create_server(("127.0.0.1", 0))
    held: list[socket.socket] = []

    def hold() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            held.append(connection)

    threading.Thread(target=hold, daemon=True).start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    listener.close()
    for connection in held:
        connection.close()


def test_an_open_under_maintenances_store_options_gives_up_on_a_store_that_never_answers(silent_store: str) -> None:
    settings = MaintenanceSettings(
        s3_endpoint=silent_store,
        s3_access_key_id="unit",
        s3_secret_access_key=SecretStr("unit"),
        store_connect_timeout_s=0.5,
        store_request_timeout_s=1.0,
    )
    raised: list[BaseException] = []

    def open_a_table() -> None:
        try:
            lance.dataset("s3://bucket/table", storage_options=settings.storage_options().in_clear())
        except (OSError, ValueError) as exc:
            raised.append(exc)

    opener = threading.Thread(target=open_a_table, daemon=True)
    opener.start()
    opener.join(_DEADLINE_S)

    assert (opener.is_alive(), len(raised)) == (False, 1), f"the open had not given up after {_DEADLINE_S} s"
