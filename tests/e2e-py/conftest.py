"""What the live suites share: the `e2e` marker, the options that ask for a drill, load or soak, and the scratch tenants.

These suites write to a deployed estate, and an offline run leaves them out by the `e2e` marker. Everything collected
here gets that marker, so a module that forgets it still never reaches a live endpoint from an offline run.
"""

import sys
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING


# Under `--import-mode=importlib` this directory is on no path, and its hyphen keeps it from being a package. On `sys.path`
# its helper modules import by name.
sys.path.insert(0, str(Path(__file__).parent))

import pytest
import requests


if TYPE_CHECKING:
    from byo_scenario import ScenarioRun, Tenant
    from measured_metrics import Measured
    from throwaway_rustfs import ThrowawayStore


_HERE = Path(__file__).parent


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark everything here `e2e`, and leave out the drills, the load legs and the soak unless the run asks for them.

    They are deselected, since `--require-live` fails on a skip. A drill takes down a dependency of the release, so the
    drills run last and no other test reads an estate that has just been down.
    """
    for item in items:
        if _HERE in item.path.parents:
            item.add_marker(pytest.mark.e2e)
    asked = {"chaos": config.getoption("--chaos"), "soak": config.getoption("--soak") is not None, "load": config.getoption("--load")}

    def unasked(item: pytest.Item) -> bool:
        return any(item.get_closest_marker(marker) and not wanted for marker, wanted in asked.items())

    held = [item for item in items if unasked(item)]
    if held:
        config.hook.pytest_deselected(items=held)
        items[:] = [item for item in items if not unasked(item)]
    items.sort(key=lambda item: item.get_closest_marker("chaos") is not None)


# `--require-live` is a module of its own so that its test can load it without the cleanup fixtures below. pytest takes
# hooks from a conftest, so they are named here.
from require_live import pytest_addoption as _require_live_option  # noqa: E402 — after the sys.path insert above
from require_live import pytest_sessionfinish  # noqa: E402


def pytest_addoption(parser: pytest.Parser) -> None:
    _require_live_option(parser)
    parser.addoption(
        "--chaos",
        action="store_true",
        default=False,
        help="run the chaos drills, which take down the dependencies of the release they run against",
    )
    parser.addoption(
        "--load",
        action="store_true",
        default=False,
        help="run the load legs, which take the estate's capacity for their duration and scale the catalog",
    )
    parser.addoption(
        "--keep-drive",
        metavar="PATH",
        default=None,
        help="keep the bring-your-own scenario's tenant past a session whose every test passed, and record its drive at PATH for the soak",
    )
    parser.addoption(
        "--soak",
        metavar="PATH",
        default=None,
        help="run the soak over the drive kept at PATH (--keep-drive), and remove its tenant once the soak passes",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Refuse to keep a drive where one is already kept, since only that record names its tenant."""
    keep_at = config.getoption("--keep-drive")
    if keep_at is not None and Path(keep_at).exists():
        raise pytest.UsageError(f"a drive is already kept at {keep_at}: soak it with `--soak {keep_at}`, or remove its tenant and the record first")


__all__ = ["pytest_addoption", "pytest_sessionfinish"]


@pytest.fixture(scope="session")
def rustfs_store() -> ThrowawayStore:
    """The throwaway RustFS that `dagger call rustfs-provisioning` binds; a skip anywhere else."""
    from throwaway_rustfs import bound_store

    store = bound_store()
    if store is None:
        pytest.skip("RASK_RUSTFS_PROVISIONING_ENDPOINT names no throwaway RustFS; `dagger call rustfs-provisioning` binds one")
    return store


@pytest.fixture
def maintenance_metrics(monkeypatch: pytest.MonkeyPatch) -> Iterator[Measured]:
    """Maintenance's own instruments, counting into a reader of the test's own."""
    from measured_metrics import measured

    with measured(monkeypatch) as reader:
        yield reader


@pytest.fixture(scope="session")
def byo_tenant(request: pytest.FixtureRequest) -> Iterator[Tenant]:
    """The scratch tenant the bring-your-own scenario runs on, removed at session end unless its drive is kept.

    A session that means to keep it names it `soak`, which tells a later sweep to leave it for the soak.
    """
    # Imported in the function so that an offline collection, which loads this file, loads no Lance client.
    from byo_scenario import Tenant
    from tenants import SOAK

    made = Tenant(intent=SOAK if request.config.getoption("--keep-drive") is not None else "byo")
    try:
        made.create()
        yield made
    finally:
        if not made.kept:
            left = made.tear_down()
            assert not left, f"the scratch tenant {made.project} was not fully removed: {left}"


@pytest.fixture(scope="session")
def byo_run(request: pytest.FixtureRequest, byo_tenant: Tenant) -> Iterator[ScenarioRun]:
    """One drive of the scenario, read by every module that asserts on it.

    With `--keep-drive`, a session whose every test passed keeps the tenant for the soak. This is torn down before
    `byo_tenant`, whose teardown then sees the tenant kept.
    """
    from byo_scenario import drive
    from kept_drive import keep, passed_whole

    run = drive(byo_tenant)
    yield run
    keep_at = request.config.getoption("--keep-drive")
    if keep_at is not None and passed_whole(request.session):
        keep(byo_tenant, run, Path(keep_at))


@pytest.fixture(scope="session", autouse=True)
def _end_the_tenants_suites_make() -> Iterator[None]:
    """End the tenants earlier runs left, and at the end every tenant this run made.

    What an earlier run left and cannot be ended is a warning. What this run leaves fails the session.
    """
    import byo_scenario as scenario
    import tenants

    if scenario.LIVE:
        try:
            swept = tenants.sweep(scenario.doors(scenario.id_token(scenario.ADMIN_USER)), scenario.CATALOG, now=datetime.now(UTC))
        except requests.RequestException as exc:
            swept = [f"the estate admin could not sign in to sweep ({type(exc).__name__})"]
        if swept:
            warnings.warn("e2e could not end tenants an earlier run left: " + "; ".join(swept), stacklevel=1)
    yield
    left = [failure for name, kind in list(tenants.MADE.items()) for failure in scenario.end_tenant(name, kind=kind)]
    assert not left, f"e2e left tenants it made on the estate: {left}"


@pytest.fixture(scope="session", autouse=True)
def _drop_what_this_run_created() -> Iterator[None]:
    """Drop the namespaces this run created through `topology.create_namespace`, and warn of those that stay.

    A namespace that still holds tables is refused with a 409, and the drop is not forced past it.
    """
    yield
    from topology import drop_created

    left = drop_created()
    if left:
        warnings.warn(
            "e2e left namespaces behind (each names why; a 409 means the namespace still holds tables): " + "; ".join(left),
            stacklevel=1,
        )
