"""What this process's database engines run while a block runs, as each driver ran it: the statements naming a table, and
how many rows each answered.

Heard through SQLAlchemy's cursor events on ``Engine``, which fire for every engine in the process, an async engine's
included, so a request served by an app's own pool is counted where its driver runs the statement.
"""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from pydantic import BaseModel
from sqlalchemy import event
from sqlalchemy.engine import Engine


class Ran(BaseModel):
    """One statement a driver ran, and the rows it answered (the driver's own count, ``-1`` where it keeps none)."""

    statement: str
    rows: int


@contextmanager
def statements_naming(table: str) -> Generator[list[Ran]]:
    """Every statement an engine of this process runs while the block does whose text names ``table``, in order."""
    ran: list[Ran] = []

    def heard(_conn: Any, cursor: Any, statement: str, *_rest: Any) -> None:  # noqa: ANN401 — SQLAlchemy's event arguments
        if table in statement:
            ran.append(Ran(statement=statement, rows=cursor.rowcount))

    event.listen(Engine, "after_cursor_execute", heard)
    try:
        yield ran
    finally:
        event.remove(Engine, "after_cursor_execute", heard)
