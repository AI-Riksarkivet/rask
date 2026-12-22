"""Closing the OpenFGA client when a service stops."""

import pytest


@pytest.mark.asyncio
async def test_a_failing_close_does_not_stop_the_teardown() -> None:
    """An error raised here would skip the rest of the shutdown."""
    from fastapi import FastAPI

    from lakehouse.governed.fga_provision import dispose

    class _Angry:
        async def close(self) -> None:
            raise RuntimeError("connection already gone")

    app = FastAPI()
    app.state.fga = _Angry()
    await dispose(app)  # must not raise
