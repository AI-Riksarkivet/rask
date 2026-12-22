"""Each database credential reaches its pods with the time it was issued, and its pods are told how often it is renewed.

The alert `DatabaseCredentialNotRenewed` compares the two: without the time it never fires, and with a wrong interval it
pages for a healthy pool or misses a stalled one. The ExternalSecret writes `now` when it asks for the credential.
"""

from lakehouse.database import CREDENTIAL_ISSUED_FILE
from tests.chart.chart_render import PROD_ARGS, containers, env_of, pod_template, render


def test_each_pools_credential_reaches_its_pods_with_its_issue_time_and_the_refresh_it_is_renewed_at() -> None:
    chart = render(*PROD_ARGS, "--set", "postgres.catalog.credentials.refreshSeconds=600")
    issued_by_the_engine = {
        doc["metadata"]["name"]: (doc["spec"]["refreshInterval"], doc["spec"]["target"].get("template"))
        for doc in chart
        if doc.get("kind") == "ExternalSecret"
        and any(source.get("sourceRef", {}).get("generatorRef", {}).get("kind") == "VaultDynamicSecret" for source in doc["spec"].get("dataFrom") or [])
    }
    projected = {
        (volume["secret"]["secretName"], tuple(sorted(item["path"] for item in volume["secret"].get("items") or [])))
        for doc in chart
        if (template := pod_template(doc)) is not None
        for volume in template["spec"].get("volumes") or []
        if (volume.get("secret") or {}).get("secretName") in issued_by_the_engine
    }
    told = {
        env_of(container).get("RASK_DATABASE_CREDENTIALS_REFRESH_SECONDS")
        for _, _, container in containers(chart)
        if "RASK_DATABASE_CREDENTIALS_DIR" in env_of(container)
    }

    stamped = {"engineVersion": "v2", "data": {"username": "{{ .username }}", "password": "{{ .password }}", CREDENTIAL_ISSUED_FILE: "{{ now | unixEpoch }}"}}
    files = tuple(sorted(("username", "password", CREDENTIAL_ISSUED_FILE)))
    assert (issued_by_the_engine, projected, told) == (
        {"rask-database-catalog": ("600s", stamped), "rask-database-maintenance": ("600s", stamped)},
        {("rask-database-catalog", files), ("rask-database-maintenance", files)},
        {"600"},
    )
