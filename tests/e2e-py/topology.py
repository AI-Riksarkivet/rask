"""The namespace a suite nests its tables under, `<warehouse>$<name>`, created at its start and dropped at session end."""

import os

import requests


#: The warehouse a suite's namespaces are created in. The default is the estate's own, at the chart's default id.
WAREHOUSE = os.environ.get("LANCE_E2E_WAREHOUSE") or "lance_catalog"


#: A user with no grant on the estate, for a test that expects a 403. `bob@example.com` will not do on the chart's estate,
#: where he administers `project:acme`. The `governance-chain` lane has another set of users (`.docker/dex.config.yaml`)
#: and names its own outsider.
OUTSIDER = os.environ.get("LANCE_E2E_OUTSIDER", "publisher@rask.internal")


#: What this run created, as `(server, namespace id, headers)`. A namespace that already existed is left out, so the
#: teardown never drops somebody else's.
CREATED: list[tuple[str, str, dict[str, str]]] = []


def namespace_id(name: str) -> str:
    """The full id of the namespace `name` in the suites' warehouse: `<WAREHOUSE>$<name>`."""
    return f"{WAREHOUSE}${name}"


def create_namespace(server: str, name: str, headers: dict[str, str], *, timeout: float = 15.0) -> str:
    """Create `<WAREHOUSE>$<name>`, or keep the one an earlier run left, and return its full id."""
    made = namespace_id(name)
    response = requests.post(f"{server.rstrip('/')}/v1/namespace/{made}/create", headers=headers, json={}, timeout=timeout)
    assert response.status_code in (200, 409), f"could not create the namespace {made!r} this suite nests under: {response.status_code} {response.text[:400]}"
    if response.status_code == 200:
        CREATED.append((server, made, dict(headers)))
    return made


def drop_created(*, timeout: float = 15.0) -> list[str]:
    """Drop what this run created, and return a line for each namespace that is still there.

    A namespace that still holds tables is refused with a 409, and its tables are left alone.
    """
    left: list[str] = []
    while CREATED:
        server, made, headers = CREATED.pop()
        try:
            response = requests.post(f"{server.rstrip('/')}/v1/namespace/{made}/drop", headers=headers, params={"purge": "true"}, json={}, timeout=timeout)
        except requests.RequestException as exc:  # noqa: PERF203 — one unreachable catalog must not hide the rest
            left.append(f"{made}: unreachable ({type(exc).__name__})")
            continue
        if response.status_code not in (200, 404):
            left.append(f"{made}: {response.status_code} {response.text[:160]}")
    return left
