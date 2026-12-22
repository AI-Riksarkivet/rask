"""A pipeline run and its tenant, kept past their session for the soak to read again minutes later.

A run passed `--keep-drive PATH` keeps them when every test passed, and one passed `--soak PATH` reads them again and removes
them once it passes. A kept tenant nobody soaks is deleted by a later session's sweep (`tenants.stale`).
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import tenants
from byo_scenario import ScenarioRun, Tenant
from correctness import Announcement, announced
from pydantic import BaseModel


class KeptDrive(BaseModel):
    """One drive and its tenant, as the session that kept it left them."""

    project: str
    #: Every table the session's pipeline made.
    tables: list[str]
    created_at: datetime
    kept_at: datetime
    #: The principal of each person the scenario names, by part, so the soak reads as the same people.
    principals: dict[str, str]
    run: ScenarioRun
    feed: list[Announcement]


def principals(tenant: Tenant) -> dict[str, str]:
    """The principal of each person `tenant` names, by the part each plays."""
    return {part: person.principal for part, person in tenant.people.items()}


def passed_whole(session: pytest.Session) -> bool:
    """Whether no test `session` has run so far failed or was skipped."""
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = getattr(reporter, "stats", {}).get("skipped", []) if reporter is not None else []
    return session.testsfailed == 0 and not skipped


def keep(tenant: Tenant, run: ScenarioRun, path: Path) -> None:
    """Record `run` on `tenant` at `path`, with what the commit feed serves of it now, and keep the tenant."""
    drive = KeptDrive(
        project=tenant.project,
        tables=list(tenant.tables),
        created_at=tenant.created_at,
        kept_at=datetime.now(UTC),
        principals=principals(tenant),
        run=run,
        feed=announced(tenant.pipeline, run),
    )
    # Written before the tenant is marked kept, so a failed write leaves the tenant to the session's own teardown.
    path.write_text(drive.model_dump_json(indent=2), encoding="utf-8")
    tenant.kept = True
    # The session's finaliser would otherwise delete it.
    tenants.forget(tenant.project)


def resume(path: Path) -> tuple[Tenant, KeptDrive]:
    """The tenant the drive at `path` was kept on, its people signed in again, and the record of the drive."""
    assert path.is_file(), f"no drive is kept at {path}: an acceptance run keeps one with `--keep-drive {path}`"
    drive = KeptDrive.model_validate_json(path.read_text(encoding="utf-8"))
    tenant = Tenant(project=drive.project)
    tenant.tables = list(drive.tables)
    tenant.created_at = drive.created_at
    return tenant, drive
