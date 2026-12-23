"""Maintenance is told every bucket the estate declares without a warehouse, so it never reports one as an orphan.

The trash purge waits for a clean report, so an orphan nobody can act on would block it for good.
"""

from pathlib import Path

import yaml

from tests.chart.chart_render import render


_ROOT = Path(__file__).resolve().parents[2]
_BASE = ("--set", "image.localImages=true", "--set-string", "auth.oidc.issuer=http://dex.local:5556")
_MAINTENANCE = ("rask-maintenance-worker",)


def _render(*extra: str) -> list[dict]:
    return list(render(*_BASE, *extra))


def _maintenance_env(docs: list[dict], env_name: str) -> dict[str, str]:
    """The env var `env_name`, verbatim, per maintenance Deployment."""
    out: dict[str, str] = {}
    for doc in docs:
        name = doc.get("metadata", {}).get("name")
        if doc.get("kind") != "Deployment" or name not in _MAINTENANCE:
            continue
        for container in doc["spec"]["template"]["spec"].get("containers") or []:
            for env in container.get("env") or []:
                if env["name"] == env_name:
                    out[name] = env.get("value") or ""
    return out


def _platform_buckets(docs: list[dict]) -> dict[str, list[str]]:
    """`MAINTENANCE_S3_PLATFORM_BUCKETS`, split, per maintenance Deployment."""
    return {name: [b for b in value.split(",") if b] for name, value in _maintenance_env(docs, "MAINTENANCE_S3_PLATFORM_BUCKETS").items()}


def test_a_renamed_root_is_exempt_under_its_new_name_only() -> None:
    """The default root name left in the platform set would hide a real orphan of that name."""
    values = yaml.safe_load((_ROOT / "chart" / "values.yaml").read_text())
    docs = _render("--set", "objectStore.bucket=root-x", "--set", "objectStore.buckets={extra-platform}")
    found = _platform_buckets(docs)

    assert set(found) == set(_MAINTENANCE), f"the platform-bucket env is missing from: {sorted(set(_MAINTENANCE) - set(found))}"
    for name, buckets in found.items():
        assert buckets == ["extra-platform"], f"{name} exempts {buckets}, wanted only the declared platform bucket (not {values['objectStore']['bucket']!r})"
    root = _maintenance_env(docs, "MAINTENANCE_S3_BUCKET")
    assert root == dict.fromkeys(_MAINTENANCE, "root-x"), f"the renamed root is not the bucket maintenance sweeps and exempts: {root}"


def test_an_empty_platform_set_adds_no_empty_bucket() -> None:
    """An empty `objectStore.buckets` splits to one empty name; only the declared data base and the client's bucket may remain."""
    docs = _render(
        "--set",
        "objectStore.buckets=null",
        "--set",
        "catalog.multibase.dataBases[0]=s3://second-store/data",
        "--set",
        "objectStore.provisioning.clients.client.buckets={client-exports}",
    )
    found = _maintenance_env(docs, "MAINTENANCE_S3_PLATFORM_BUCKETS")

    assert set(found) == set(_MAINTENANCE), f"the platform-bucket env is missing from: {sorted(set(_MAINTENANCE) - set(found))}"
    for name, value in found.items():
        assert value == "second-store,client-exports", f"{name} misses a declared bucket, or carries an empty or stray one: {value!r}"
