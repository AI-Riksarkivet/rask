"""The statements every SQLAlchemy engine of this process runs during a block, an app's own pool included."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from pydantic import BaseModel
from sqlalchemy import event
from sqlalchemy.engine import Engine


class Ran(BaseModel):
    """One statement a driver ran; `rows` is the driver's own count, -1 where it keeps none."""

    statement: str
    parameters: Any
    rows: int


@contextmanager
def statements_naming(table: str) -> Generator[list[Ran]]:
    """Every statement run during the block whose text names `table`, in order."""
    ran: list[Ran] = []

    def heard(_conn: Any, cursor: Any, statement: str, parameters: Any, *_rest: Any) -> None:  # noqa: ANN401 — SQLAlchemy's event arguments
        if table in statement:
            ran.append(Ran(statement=statement, parameters=parameters, rows=cursor.rowcount))

    event.listen(Engine, "after_cursor_execute", heard)
    try:
        yield ran
    finally:
        event.remove(Engine, "after_cursor_execute", heard)
