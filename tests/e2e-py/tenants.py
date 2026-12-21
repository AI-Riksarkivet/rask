"""The scratch tenants the live suites make on a deployed estate: their names, the record of those this run made, and
their end through the catalog's doors ([[XC-242]]).

A NAME SAYS WHAT MADE IT AND WHEN: ``<intent>-<yyyymmddHHMM>-<hex>``, the intent one of :data:`INTENTS` and the stamp
the UTC minute the name was made. ``soak`` names the scenario's tenant in a run that means to keep its drive for the
soak (``kept_drive``), ``byo`` the scenario's tenant otherwise, and every other intent a module's own tenant or
warehouse. Anything else on the estate is not this suite's, so a sweep reads the name and nothing else, and leaves
every name of another shape alone.

THE SWEEP at a session's start ends the suite's tenants an earlier run left: those stamped more than
:data:`STALE_AFTER` ago, and a kept drive's once its soak window and :data:`SOAK_GRACE` have passed, since a drive
nobody soaked is removed by nothing else. ITS LIMIT: a name carries when it was made and not the soak window its run
meant to keep it for, so the sweep judges a kept drive by the sweeping session's own :data:`SOAK_SECONDS`, and a drive
kept for a longer window than that session's is ended once that session's window and the grace have passed. THE RECORD (:data:`MADE`) is appended at each tenant's first door, as
``topology.CREATED`` is for namespaces, and a tenant leaves it once its end landed or the session keeps it for the
soak; the session's finaliser ends what is still recorded and reports what it could not.

Each step of an end is asked whatever the step before it answered: a catalog that drops the connection on the
warehouse's delete still gets the project's, and the answer names both.
"""

import os
import re
import time
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

import requests
from lance_namespace import ErrorCode


type Kind = Literal["project", "warehouse"]

#: The intent of the scenario's tenant in a run that keeps its drive for the soak.
SOAK: Final = "soak"
#: Every intent a suite names what it makes by: the scenario's tenant, criterion 2's tenant B (``c2b``), the container
#: tier's warehouses (``e2edel``) and each module's scratch tenant (``scratch_tenant.provisioned``).
INTENTS: Final = frozenset(
    {"byo", SOAK, "c2b", "e2edel", "branch", "dexclient", "erasure", "guard", "iso-a", "iso-b", "judge", "lh527", "lh528", "load", "said", "whiso"}
)
#: How old a suite's tenant is before a later session's sweep ends it: longer than any session runs.
STALE_AFTER: Final = timedelta(hours=6)
#: How long past its soak window a kept drive's tenant waits for its soak before a sweep ends it.
SOAK_GRACE: Final = timedelta(days=3)
#: How long the estate runs from the moment a drive was kept before the soak reads it: five minutes unless the run says
#: otherwise (owner, 2026-12-21: a soak waits minutes, never a day).
SOAK_SECONDS: Final = float(os.environ.get("LANCE_E2E_SOAK_SECONDS", str(5 * 60)))

_STAMP: Final = "%Y%m%d%H%M"
_NAME: Final = re.compile(r"(?P<intent>[a-z0-9]+(?:-[a-z0-9]+)*)-(?P<stamp>\d{12})-[0-9a-f]{8}")

#: What this run made and has not ended, by id, with what its id names: a project whose warehouse has its id, or a
#: warehouse of a project the run did not make.
MADE: dict[str, Kind] = {}


def stamped(intent: str, *, now: datetime | None = None) -> str:
    """A new name for what ``intent`` makes, stamped with ``now`` (the wall clock unless given).

    Raises:
        ValueError: ``intent`` is not one of :data:`INTENTS`, so no sweep would ever end it.
    """
    if intent not in INTENTS:
        raise ValueError(f"{intent!r} is no intent a sweep ends; add it to tenants.INTENTS")
    return f"{intent}-{(now or datetime.now(UTC)):{_STAMP}}-{uuid.uuid4().hex[:8]}"


def _made_at(name: str) -> tuple[str, datetime] | None:
    """The intent and the stamp of a name a suite made, or ``None`` for any other name."""
    matched = _NAME.fullmatch(name)
    if matched is None or matched["intent"] not in INTENTS:
        return None
    try:
        return matched["intent"], datetime.strptime(matched["stamp"], _STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


def stale(names: Iterable[str], *, now: datetime) -> list[str]:
    """Those of ``names`` a sweep at ``now`` ends, in their order: a suite's, made longer ago than it may run, or a kept
    drive's past its soak window and grace."""
    soak_kept = timedelta(seconds=SOAK_SECONDS) + SOAK_GRACE
    found: list[str] = []
    for name in names:
        made = _made_at(name)
        if made is not None and now - made[1] > (soak_kept if made[0] == SOAK else STALE_AFTER):
            found.append(name)
    return found


def record(name: str, kind: Kind = "project") -> None:
    """Record ``name`` as made by this run, before its first door, so a door that landed and lost its answer is ended too."""
    MADE[name] = kind


def forget(name: str) -> None:
    """Take ``name`` off the record: it is ended, or the session keeps it for the soak."""
    MADE.pop(name, None)


def end(http: requests.Session, catalog: str, name: str, *, kind: Kind = "project") -> list[str]:
    """End ``name`` through the catalog's doors: for a project, every warehouse it holds and then the project, and for a
    warehouse, that one; what failed, one line per step. Taken off the record once nothing failed.

    Each warehouse goes by its cascade with ``purge_bucket``, which takes its tables, their trash and their grants, so
    nothing is dropped one by one, and with ``force``, so a protection a suite armed does not keep it. A 404 is an end an
    earlier attempt landed.
    """
    base = catalog.rstrip("/")
    failed: list[str] = []
    if kind == "project":
        try:
            held = sorted({entry["id"] for entry in _listed(http, f"{base}/management/v1/warehouses", "warehouses") if entry.get("project") == name} | {name})
        except requests.RequestException as exc:
            failed.append(f"{name} warehouses: unlisted ({type(exc).__name__})")
            held = [name]
    else:
        held = [name]
    steps = [
        (f"warehouse {warehouse}", f"{base}/management/v1/warehouses/{warehouse}", {"cascade": "true", "purge_bucket": "true", "force": "true"}, 120.0)
        for warehouse in held
    ]
    if kind == "project":
        steps.append(("project", f"{base}/management/v1/projects/{name}", {}, 60.0))
    for what, url, params, timeout in steps:
        outcome = _ended(http, url, params, timeout)
        if outcome is not None:
            failed.append(f"{name} {what}: {outcome}")
    if not failed:
        forget(name)
    return failed


#: How long one end step is asked again while a delete of it still runs: a warehouse holding a load run's tables
#: (about 1,300) took over five minutes to cascade, at about 4 tables a second (measured 2026-12-19, XC-244).
ENDS_WITHIN: Final = timedelta(minutes=20)


def _ended(http: requests.Session, url: str, params: dict[str, str], timeout: float) -> str | None:
    """Ask the delete at ``url`` until it ends; ``None`` once it answered 200 or 404, else what it answered last.

    A delete that outlives its caller's wait keeps running on the catalog, which refuses a second one beside it 409 code
    14 and finishes it when asked again once the first has stopped, so both are asked again within :data:`ENDS_WITHIN`.
    """
    deadline = time.monotonic() + ENDS_WITHIN.total_seconds()
    while True:
        try:
            answer = http.delete(url, params=params, timeout=timeout)
        except requests.Timeout as exc:
            last = f"unanswered ({type(exc).__name__})"
        except requests.RequestException as exc:
            return f"unanswered ({type(exc).__name__})"
        else:
            if answer.status_code in (200, 404):
                return None
            last = f"{answer.status_code} {answer.text[:200]}"
            if not (answer.status_code == 409 and _code(answer) == ErrorCode.CONCURRENT_MODIFICATION):
                return last
        if time.monotonic() > deadline:
            return f"{last}, still running after {ENDS_WITHIN}"
        time.sleep(10)


def _code(answer: requests.Response) -> int | None:
    try:
        body = answer.json()
    except ValueError:
        return None
    return body.get("code") if isinstance(body, dict) else None


def _listed(http: requests.Session, url: str, key: str) -> Iterator[dict[str, str]]:
    """Every entry a paged management listing at ``url`` serves under ``key``, its id and its other string fields."""
    params: dict[str, str] = {}
    while True:
        answer = http.get(url, params=params, timeout=60)
        answer.raise_for_status()
        page = answer.json()
        yield from ({field: str(value) for field, value in entry.items() if isinstance(value, str)} for entry in page[key])
        if not page.get("page_token"):
            return
        params["page_token"] = str(page["page_token"])


def sweep(http: requests.Session, catalog: str, *, now: datetime) -> list[str]:
    """End every warehouse and project a suite made that :func:`stale` names at ``now``; what failed."""
    base = catalog.rstrip("/")
    failed: list[str] = []
    # Each listing names its entries under its own field: a warehouse's `id`, a project's `project` (ProjectResponse).
    listings: tuple[tuple[Kind, str, str, str], ...] = (
        ("warehouse", f"{base}/management/v1/warehouses", "warehouses", "id"),
        ("project", f"{base}/management/v1/projects", "projects", "project"),
    )
    for kind, url, key, field in listings:
        try:
            names = [entry[field] for entry in _listed(http, url, key)]
        except requests.RequestException as exc:
            failed.append(f"listing the {key}: {type(exc).__name__}")
            continue
        for name in stale(names, now=now):
            failed += end(http, catalog, name, kind=kind)
    return failed
