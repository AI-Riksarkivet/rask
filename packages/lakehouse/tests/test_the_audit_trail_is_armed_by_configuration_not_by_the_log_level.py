"""`RASK_AUDIT_ENABLED` alone decides whether a service writes its audit trail.

The trail is a logger, and one whose level is not set takes the root's, which `RASK_LOG_LEVEL` sets.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI, Request

from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.schemas.health import Readiness, ReadinessStatus
from lakehouse.service_app.factory import build_service_app


@pytest.fixture(autouse=True)
def _restore_audit_logger():
    """Puts back the level of a logger the whole process shares."""
    log = logging.getLogger(AUDIT_LOGGER)
    root = logging.getLogger()
    before, root_before = log.level, root.level
    yield
    log.setLevel(before)
    root.setLevel(root_before)


async def _ready(_request: Request) -> Readiness:
    return Readiness(status=ReadinessStatus.ready)


def _lakehouse_app(*, audit_enabled: bool) -> FastAPI:
    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield

    return build_service_app(
        title="t",
        docs_enabled=False,
        audit_enabled=audit_enabled,
        lifespan=_lifespan,
        log=logging.getLogger("t"),
        ready_check=_ready,
        max_body_bytes=1024,
        request_deadline_seconds=30.0,
    )


def test_the_flag_can_turn_the_trail_off_even_at_info() -> None:
    logging.getLogger().setLevel(logging.INFO)
    _lakehouse_app(audit_enabled=False)
    assert not logging.getLogger(AUDIT_LOGGER).isEnabledFor(logging.INFO), (
        "audit_enabled=False left the trail emitting, so the flag is decorative and the log level is the real switch"
    )


def test_the_trail_survives_a_quieter_app_log_level() -> None:
    """An operator who sets `RASK_LOG_LEVEL=WARNING` wants fewer log lines, and must not lose the audit evidence."""
    _lakehouse_app(audit_enabled=True)
    logging.getLogger().setLevel(logging.WARNING)
    assert logging.getLogger(AUDIT_LOGGER).isEnabledFor(logging.INFO), (
        "RASK_LOG_LEVEL=WARNING silenced the audit stream, so raising the app's log level deletes the compliance trail"
    )
