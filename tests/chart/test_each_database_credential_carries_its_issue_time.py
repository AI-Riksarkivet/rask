"""Each credential ESO delivers a pool on the catalog's database reaches its pods with the time it was issued, and every
pod that reads it is told the refresh it is renewed at ([[LH-614]]).

A pool exports when its credential was issued, from the stamp beside its files (`lakehouse.database.CREDENTIAL_ISSUED_FILE`),
and the refresh its environment gives it, and `DatabaseCredentialNotRenewed` pages when the one is older than two of the
other. A Secret written without the stamp, or a volume that projects the credential without it, leaves that alert blind,
and a refresh other than ESO's pages a healthy pool or misses a stalled one. The ExternalSecret writes ESO's ``now`` at
the render that calls the generator, which is the issue.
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
