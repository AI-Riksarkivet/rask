"""A native library's panic is told apart from a request to stop, so that a panic ends no loop and a stop is always obeyed.

pyo3 raises a Rust panic as `pyo3_runtime.PanicException`, a BaseException no module exports, so one is recognised by
being neither an Exception nor a request to stop.
"""

import asyncio

import pytest

from lakehouse.process.supervision import is_panic


class _Panic(BaseException):
    """Where `pyo3_runtime.PanicException` sits: a BaseException that is no Exception and no request to stop."""


@pytest.mark.parametrize(
    ("raised", "panic"),
    [
        pytest.param(RuntimeError("a fault"), False, id="an-exception"),
        pytest.param(asyncio.CancelledError(), False, id="a-cancellation"),
        pytest.param(SystemExit(70), False, id="an-exit"),
        pytest.param(_Panic("called `Option::unwrap()` on a `None` value"), True, id="a-native-panic"),
        pytest.param(BaseExceptionGroup("in a task group", [_Panic("a panic")]), True, id="a-group-of-a-panic"),
        pytest.param(BaseExceptionGroup("in a task group", [_Panic("a panic"), asyncio.CancelledError()]), False, id="a-group-with-a-stop"),
    ],
)
def test_a_panic_is_neither_an_exception_nor_a_request_to_stop(raised: BaseException, panic: bool) -> None:
    assert is_panic(raised) is panic
