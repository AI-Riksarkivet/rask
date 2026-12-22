"""The deadline a request must begin its answer by.

Never cancel the door at the deadline (ADR 0203). A door undoes half-done work in its own `except Exception` blocks, which a
cancellation skips. So the caller is answered and the door runs on to its end, its late answer dropped.
"""

import asyncio
import logging
from contextlib import suppress

from lance_namespace import ErrorCode
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lakehouse.problems.envelope import send_problem
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError, error_response
from lakehouse.process.request_commits import CommitMark, LateCommitRefusedError, marking
from lakehouse.process.supervision import is_fault


class RequestDeadlineMiddleware:
    """Answer a request that has not begun its answer within `seconds`: 503, or 500 once its write has begun a commit.

    After the 503, a commit the door would begin on the catalog's database is refused; a Lance commit or an OpenFGA write is
    not (`lakehouse.process.request_commits`). An answer already begun runs on with no deadline.
    """

    def __init__(self, app: ASGIApp, *, seconds: float, log: logging.Logger) -> None:
        if seconds <= 0:
            raise ValueError(f"a request deadline is a positive number of seconds, got {seconds}")
        self._app = app
        self._seconds = seconds
        self._log = log
        #: The doors still running after their caller was answered, held so none is garbage-collected before it ends.
        self._running_on: set[asyncio.Task[None]] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        begun = asyncio.Event()
        mark = CommitMark()
        answered = False

        async def guarded(message: Message) -> None:
            if answered:
                return
            if message["type"] == "http.response.start":
                begun.set()
            await send(message)

        async def serve() -> None:
            marking(mark)
            await self._app(scope, receive, guarded)

        door = asyncio.create_task(serve())
        try:
            await asyncio.wait_for(asyncio.shield(door), timeout=self._seconds)
            return
        except TimeoutError:
            # A door that is done raised this itself, inside its deadline: its failure is answered as any other door's.
            if door.done() or begun.is_set():
                await door
                return
        except asyncio.CancelledError:
            await self._cancel(door, scope, mark)
            raise
        answered = True
        self._running_on.add(door)
        door.add_done_callback(lambda ended: self._ended(ended, scope))
        await self._answer_late(scope, receive, send, mark=mark)

    async def _cancel(self, door: asyncio.Task[None], scope: Scope, mark: CommitMark) -> None:
        """Cancel the door with its request, as the server does when it shuts down, and log a commit it had begun."""
        if mark.begun:
            self._log.warning("request_cancelled_after_its_commit_began", extra={"method": scope.get("method"), "path": scope.get("path")})
        door.cancel()
        with suppress(asyncio.CancelledError):
            await door

    async def _answer_late(self, scope: Scope, receive: Receive, send: Send, *, mark: CommitMark) -> None:
        commit_begun = mark.settle()
        self._log.error(
            "request_deadline_passed",
            extra={"method": scope.get("method"), "path": scope.get("path"), "seconds": self._seconds, "commit_begun": commit_begun},
        )
        if commit_begun:
            await _answer_outcome_unknown(scope, receive, send, seconds=self._seconds)
        else:
            await _answer_unavailable(send, self._seconds)

    def _ended(self, door: asyncio.Task[None], scope: Scope) -> None:
        """Log how a door that ran on past its deadline ended."""
        self._running_on.discard(door)
        where = {"method": scope.get("method"), "path": scope.get("path")}
        if door.cancelled():
            self._log.warning("request_past_its_deadline_cancelled", extra=where)
            return
        failure = door.exception()
        if failure is None:
            self._log.info("request_past_its_deadline_finished", extra=where)
        elif isinstance(failure, LateCommitRefusedError):
            self._log.warning("request_past_its_deadline_refused_its_commit", extra=where)
        elif is_fault(failure):
            self._log.error("request_past_its_deadline_failed", exc_info=failure, extra=where)


async def _answer_unavailable(send: Send, seconds: float) -> None:
    await send_problem(
        send,
        ErrorCode.SERVICE_UNAVAILABLE,
        status=503,
        title="Service Unavailable",
        slug="request-deadline",
        detail=f"the request did not finish within {seconds:.0f} s and runs on; its outcome is unknown, so read what it changes before retrying it",
    )


async def _answer_outcome_unknown(scope: Scope, receive: Receive, send: Send, *, seconds: float) -> None:
    """Answer as the app's handler answers a commit whose outcome is unknown."""
    unknown = CommitOutcomeUnknownError(f"the request did not finish within {seconds:.0f} s, and its commit had begun, so it may have applied")
    await error_response(unknown)(scope, receive, send)


__all__ = ["RequestDeadlineMiddleware"]
