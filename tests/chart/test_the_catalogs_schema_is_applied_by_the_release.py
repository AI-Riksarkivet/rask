"""The release applies the catalog's database schema, and a pod that reads the catalog's database works only once it is
applied (ADR 0230 §11, [[LH-613]], [[LH-616]]).

The migration is a plain Job named by the release revision, applied with the release so `--wait-for-jobs` waits for it
beside the pods (a Helm hook would deadlock that wait), and an Argo CD `Sync` hook. It runs the catalog's own image as
the migrator role, on a credential the store's database engine issues the Job itself for the one migration
([[LH-614]]): the Job logs in to the store as its own ServiceAccount, holds the credential in memory, and no Secret,
generator or mount carries it; the credential and the Job's store login live the Job's deadline at most. Each catalog
pod's init step waits for the schema as the catalog's role, and each maintenance pod's as maintenance's, from a mounted
file. Each file is readable by its owner and the pod's group, which the pod names as the image's user, and by no other
account; no database credential rides any environment.
"""

import json

from tests.chart.chart_render import DEFAULT_ARGS, env_of, render, store_identities


_CREDENTIAL_DIR = "/var/run/secrets/rask/database"
#: `USER 10001` in .docker/rest-catalog.dockerfile.
_IMAGE_USER = 10001
#: Where the migration takes its credential from: the store's login and engine, and no directory of files.
_MIGRATORS_SOURCE = {
    "RASK_SECRET_STORE_ROLE": "rask-database-migrator",
    "RASK_DATABASE_CREDENTIALS_MOUNT": "database",
    "RASK_DATABASE_ENGINE_ROLE": "rask-migrator",
    "RASK_DATABASE_CREDENTIALS_DIR": None,
}


def _workload(docs: tuple[dict, ...], kind: str, name: str) -> dict:
    found = [doc for doc in docs if doc.get("kind") == kind and doc["metadata"]["name"] == name]
    assert len(found) == 1, f"the release renders {len(found)} {kind} named {name}"
    return found[0]


def _credential(pod: dict, container: dict) -> tuple[str | None, int | None, int | None, list[str]]:
    """The Secret the pod's `database-credential` volume mounts, its files' mode, the pod's fsGroup, and where
    ``container`` mounts it."""
    secrets = [volume["secret"] for volume in pod.get("volumes") or [] if volume["name"] == "database-credential"]
    mounts = [mount["mountPath"] for mount in container.get("volumeMounts") or [] if mount["name"] == "database-credential"]
    fs_group = (pod.get("securityContext") or {}).get("fsGroup")
    if not secrets:
        return None, None, fs_group, mounts
    return secrets[0]["secretName"], secrets[0].get("defaultMode"), fs_group, mounts


def _secret_env(docs: tuple[dict, ...]) -> list[str]:
    """Every env entry of the catalog's pods, maintenance's and the migration Job that takes its value from a Secret."""
    found = []
    for doc in docs:
        if doc.get("kind") not in {"Deployment", "Job"} or not doc["metadata"]["name"].startswith(("rask-catalog", "rask-maintenance-worker")):
            continue
        pod = doc["spec"]["template"]["spec"]
        for container in [*(pod.get("initContainers") or []), *pod["containers"]]:
            found += [f"{doc['metadata']['name']}/{container['name']}: {entry['name']}" for entry in container.get("env") or [] if "valueFrom" in entry]
            found += [f"{doc['metadata']['name']}/{container['name']}: envFrom" for _ in container.get("envFrom") or []]
    return found


def test_the_release_migrates_the_catalogs_schema_and_each_pod_reading_it_waits_for_it() -> None:
    docs = render(*DEFAULT_ARGS)

    job = _workload(docs, "Job", "rask-catalog-migrate-r1")
    catalog = _workload(docs, "Deployment", "rask-catalog")
    maintenance = _workload(docs, "Deployment", "rask-maintenance-worker")
    job_pod, catalog_pod, maintenance_pod = (workload["spec"]["template"]["spec"] for workload in (job, catalog, maintenance))
    [migrate] = job_pod["containers"]
    assert [init["name"] for init in catalog_pod.get("initContainers") or []] == ["schema"]
    assert [init["name"] for init in maintenance_pod.get("initContainers") or []] == ["schema"]
    [schema] = catalog_pod["initContainers"]
    [server] = catalog_pod["containers"]
    [maintenance_schema] = maintenance_pod["initContainers"]
    [worker] = maintenance_pod["containers"]

    assert "helm.sh/hook" not in job["metadata"].get("annotations", {})
    assert job["metadata"]["annotations"]["argocd.argoproj.io/hook"] == "Sync"
    assert job["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/component"] == "catalog-migrate"
    assert (migrate["image"], migrate["args"], "command" in migrate) == (server["image"], ["python", "-m", "catalog.schema", "migrate"], False)
    told = env_of(migrate)
    assert _credential(job_pod, migrate) == (None, None, _IMAGE_USER, [])
    assert {name: told.get(name) for name in _MIGRATORS_SOURCE} == _MIGRATORS_SOURCE
    assert "openbao-identity" in [mount["name"] for mount in migrate["volumeMounts"]]
    assert [doc["kind"] for doc in docs if doc["metadata"]["name"] == "rask-database-migrator"] == []
    identities, deadline = store_identities(docs), job["spec"]["activeDeadlineSeconds"]
    engine, login = json.loads(identities["database-role-rask-migrator.json"]), json.loads(identities["role-rask-database-migrator.json"])
    assert (engine["default_ttl"], engine["max_ttl"], login["token_ttl"], login["token_max_ttl"], told["RASK_DATABASE_STATEMENT_TIMEOUT_SECONDS"]) == (
        deadline,
        deadline,
        f"{deadline}s",
        f"{deadline}s",
        str(deadline),
    )
    # The Job's token issues its credential and nothing else, and may end itself, which ends the credential with it.
    assert json.loads(identities["policy-rask-database-migrator.json"]) == {
        "path": {
            "database/creds/rask-migrator": {"capabilities": ["read"]},
            "auth/token/lookup-self": {"capabilities": ["read"]},
            "auth/token/revoke-self": {"capabilities": ["update"]},
        }
    }
    assert (schema["image"], schema["args"]) == (server["image"], ["python", "-m", "catalog.schema", "wait"])
    assert schema["securityContext"] == server["securityContext"]
    assert _credential(catalog_pod, schema) == ("rask-database-catalog", 0o440, _IMAGE_USER, [_CREDENTIAL_DIR])
    assert _credential(catalog_pod, server) == ("rask-database-catalog", 0o440, _IMAGE_USER, [_CREDENTIAL_DIR])
    assert (maintenance_schema["image"], maintenance_schema["args"]) == (server["image"], ["python", "-m", "catalog.schema", "wait"])
    assert maintenance_schema["securityContext"] == worker["securityContext"]
    assert _credential(maintenance_pod, maintenance_schema) == ("rask-database-maintenance", 0o440, _IMAGE_USER, [_CREDENTIAL_DIR])
    assert _credential(maintenance_pod, worker) == ("rask-database-maintenance", 0o440, _IMAGE_USER, [_CREDENTIAL_DIR])
    assert _secret_env(docs) == []
