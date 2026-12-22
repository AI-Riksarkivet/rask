"""Every lakehouse container bounds glibc's arenas and has Arrow allocate through glibc.

glibc sizes its arena count by the host's cores, which a CPU quota does not hide, and memory freed in one arena is not
reused by another, so a pod's memory climbs until it is killed. `MALLOC_ARENA_MAX` bounds glibc alone, so pyarrow, whose
default pool is mimalloc, must be put on `system` as well.
"""

import pytest

from tests.chart.chart_render import DEFAULT_ARGS, containers, env_of, render


#: The lakehouse's containers, by name.
LAKEHOUSE = frozenset({"catalog", "worker"})

#: The chart sets 2; up to 4 leaves room to trade memory for less waiting on an arena's lock.
MAX_ARENAS = 4


def _lakehouse_containers() -> list[tuple[str, str, dict]]:
    return [row for row in containers(render(*DEFAULT_ARGS)) if row[1] in LAKEHOUSE]


@pytest.mark.parametrize("service", sorted(LAKEHOUSE))
def test_the_container_bounds_its_arena_count(service: str) -> None:
    rows = [(where, env_of(c)) for where, name, c in _lakehouse_containers() if name == service]
    assert rows, f"no rendered container named {service}"

    for where, env in rows:
        assert "MALLOC_ARENA_MAX" in env, (
            f"{where}/{service} sets no MALLOC_ARENA_MAX, so glibc sizes its arena cap from the host's "
            f"cores (64 here) against a one-CPU quota; measured 34-59 live arenas of 64MB each"
        )
        value = env["MALLOC_ARENA_MAX"]
        assert value.isdigit(), f"{where}/{service} sets MALLOC_ARENA_MAX={value!r}, which glibc cannot parse as a count"
        assert 1 <= int(value) <= MAX_ARENAS, f"{where}/{service} sets MALLOC_ARENA_MAX={value}, outside the stated budget of 1..{MAX_ARENAS}"


def test_every_container_routes_arrow_through_the_allocator_the_arena_bound_governs() -> None:
    pools = {f"{where}/{name}": env_of(c).get("ARROW_DEFAULT_MEMORY_POOL") for where, name, c in _lakehouse_containers()}

    assert pools, "no lakehouse container rendered"
    assert {where: pool for where, pool in pools.items() if pool != "system"} == {}
