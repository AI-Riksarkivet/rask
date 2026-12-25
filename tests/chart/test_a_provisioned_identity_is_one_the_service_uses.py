"""Every lakehouse workload reaches the object store with its ServiceAccount token, under the policy provisioned for its
account, and the development Dex issues the lakehouse's audience only to the clients it declares.

No workload holds a store key. The store grants a verified token the canned policy its `sub` names, so a policy written
under another account's name leaves the workload with none.
"""

import itertools
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.chart.chart_render import containers, env_of, render, render_fixture


REPO = Path(__file__).resolve().parents[2]

#: Every lakehouse workload that reaches the object store: its container, and the prefix of that container's settings.
STORE_CLIENTS = {
    "Deployment/rask-catalog": ("catalog", "LANCE"),
    "Deployment/rask-catalog-rows": ("catalog", "LANCE"),
    "Deployment/rask-maintenance-worker": ("worker", "MAINTENANCE"),
}


def _estate() -> tuple[dict, ...]:
    return render("--set", "image.localImages=true", "-f", str(REPO / "deploy/values-local.yaml"))


def _pod(docs: tuple[dict, ...], workload: str) -> dict:
    kind, name = workload.split("/", 1)
    [doc] = [doc for doc in docs if doc.get("kind") == kind and doc["metadata"]["name"] == name]
    return doc["spec"]["template"]["spec"]


def _store_server() -> dict[str, str]:
    [server] = [env_of(container) for _, name, container in containers(render_fixture("rustfs")) if name == "rustfs"]
    return server


def test_the_store_grants_a_token_only_the_policy_its_subject_names() -> None:
    """A role policy would be granted to every ServiceAccount token in the cluster. The store verifies a token with the keys
    the issuer mirror serves."""
    chart = _estate()
    server = _store_server()
    [mirror] = [doc for doc in chart if doc.get("kind") == "Service" and doc["metadata"]["name"] == "rask-issuer-mirror"]
    origin = f"http://{mirror['metadata']['name']}:{mirror['spec']['ports'][0]['port']}"
    [catalog] = [env_of(container) for workload, name, container in containers(chart) if workload == "Deployment/rask-catalog" and name == "catalog"]

    assert (server["RUSTFS_IDENTITY_OPENID_CLAIM_NAME"], "RUSTFS_IDENTITY_OPENID_ROLE_POLICY" in server) == ("sub", False)
    assert (server["RUSTFS_IDENTITY_OPENID_CONFIG_URL"], server["RUSTFS_OUTBOUND_ALLOW_ORIGINS"]) == (f"{origin}/.well-known/openid-configuration", origin)
    assert server["RUSTFS_IDENTITY_OPENID_ISSUER"] == catalog["RASK_SA_ISSUER"]


@pytest.mark.parametrize("workload", sorted(STORE_CLIENTS))
def test_each_workload_presents_the_store_identity_the_chart_provisions_for_its_account(workload: str) -> None:
    chart = _estate()
    container_name, prefix = STORE_CLIENTS[workload]
    pod = _pod(chart, workload)
    [container] = [container for container in pod["containers"] if container["name"] == container_name]
    env = env_of(container)
    token_dir = str(Path(env[f"{prefix}_S3_WEB_IDENTITY_TOKEN_FILE"]).parent)
    [mounted] = [mount["name"] for mount in container["volumeMounts"] if mount["mountPath"] == token_dir]
    [audience] = [
        source["serviceAccountToken"]["audience"]
        for volume in pod["volumes"]
        if volume["name"] == mounted
        for source in volume["projected"]["sources"]
        if "serviceAccountToken" in source
    ]
    account = pod["serviceAccountName"]
    [hook] = [
        container for workload_, name, container in containers(chart) if workload_.startswith("Job/rask-object-store-provisioning-r") and name == "provision"
    ]
    [identities] = [doc["data"] for doc in chart if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "rask-object-store-identities"]
    held = sorted(name for name in env if name.endswith(("_ACCESS_KEY_ID", "_SECRET_ACCESS_KEY")))

    written = {arg.split("=", 1)[0]: json.loads(arg.split("=", 1)[1]) for flag, arg in zip(hook["args"], hook["args"][1:], strict=False) if flag == "--policy"}
    declared = json.loads(identities[f"{account}.json"])

    assert (audience, held) == (_store_server()["RUSTFS_IDENTITY_OPENID_CLIENT_ID"], [])
    assert (written.get(f"system:serviceaccount:default:{account}"), declared["Version"]) == (declared, "2012-10-17")


#: The lakehouse services whose doors verify a person's token.
_LAKEHOUSE_DOORS = ("rask-catalog",)


def test_the_lakehouse_doors_check_the_audience_the_idp_issues_to_the_clients_it_trusts(tmp_path: Path) -> None:
    """Dex puts an audience in a client's token only when the audience's own client lists that client in `trustedPeers`.

    The audience client is confidential, since anyone could sign in as a public one and skip that trust. A browser app
    holds no secret, so its code is bound to an S256 challenge, which Dex enforces for every client. `rask-web` registers
    no redirect, so no browser signs in through it.
    """
    chart = render("--set", "image.localImages=true", "-f", str(REPO / "deploy/values-local.yaml"))
    client = {"id": "a-client", "secret": "a-client-secret", "redirectURIs": ["http://localhost:9999/auth/callback"]}
    browser = {"id": "a-browser-app", "public": True, "redirectURIs": ["http://localhost:9999/auth/callback"]}
    # Two values files, as two repositories would supply them, must merge.
    one, other = tmp_path / "one.yaml", tmp_path / "other.yaml"
    one.write_text(yaml.safe_dump({"clients": {"a-client": {"secret": client["secret"], "redirectURIs": client["redirectURIs"]}}}))
    other.write_text(
        yaml.safe_dump(
            {
                "clients": {
                    "a-browser-app": {
                        "public": True,
                        "redirectURIs": browser["redirectURIs"],
                        "allowedOrigins": ["http://localhost:9999"],
                        "postLogoutRedirectURIs": ["http://localhost:9999/"],
                        "trustedPeers": ["a-client"],
                    }
                }
            }
        )
    )
    fixture = render_fixture("dex", "-f", str(one), "-f", str(other))
    [config] = [yaml.safe_load(doc["data"]["config.yaml"]) for doc in fixture if doc.get("kind") == "ConfigMap"]
    clients = {client["id"]: client for client in config["staticClients"]}
    doors = {
        doc["metadata"]["name"]: env_of(container).get("RASK_OIDC_AUDIENCE")
        for doc in chart
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] in _LAKEHOUSE_DOORS
        for container in doc["spec"]["template"]["spec"]["containers"][:1]
    }

    [audience] = set(doors.values())
    others = sorted(set(clients) - {audience})
    assert sorted(doors) == sorted(_LAKEHOUSE_DOORS)
    assert (clients[audience].get("public", False), sorted(clients[audience].get("trustedPeers", []))) == (False, others)
    assert clients["a-client"] == {"name": "a-client", **client}
    assert clients["a-browser-app"] == {
        "name": "a-browser-app",
        **browser,
        "postLogoutRedirectURIs": ["http://localhost:9999/"],
        "trustedPeers": ["a-client"],
    }
    assert config["web"]["allowedOrigins"] == ["http://localhost:5173", "http://localhost:9999"]
    assert (sorted(clients["rask-web"]), config["oauth2"]["pkce"]) == (["id", "name", "secret"], {"enforce": True, "codeChallengeMethodsSupported": ["S256"]})


@pytest.mark.parametrize(
    ("browser", "refusal"),
    [
        pytest.param(
            {"a-browser-app": {"public": True, "secret": "leaked", "redirectURIs": ["http://localhost:9999/auth/callback"]}},
            'clients "a-browser-app" is public and names a secret: a public client holds none',
            id="a-secret",
        ),
        pytest.param(
            {"a-browser-app": {"public": True}},
            'clients "a-browser-app" is public and names no redirectURIs: Dex then accepts any loopback, out-of-band or device redirect',
            id="no-redirect",
        ),
        pytest.param(
            [{"id": "a-browser-app", "public": True, "redirectURIs": ["http://localhost:9999/auth/callback"]}],
            "clients is a map of entries keyed by client id",
            id="a-list-which-would-replace-every-other-files-clients",
        ),
        pytest.param(
            {"a-browser-app": {"public": True, "redirectURIs": ["http://localhost:9999/auth/callback"], "trustedPeers": ["nobody"]}},
            'clients "a-browser-app" trusts "nobody", which is no client this Dex declares',
            id="a-peer-no-client-declares",
        ),
    ],
)
def test_a_dex_client_declared_wrongly_is_refused_at_the_render(browser: object, refusal: str) -> None:
    """A trusted peer no client declares would trust whoever later registers that id."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_fixture("dex", "--set-json", f"clients={json.dumps(browser)}")
    assert refusal in refused.value.stderr


#: A client's policy: objects under a folder of its own bucket.
_WRITER: dict[str, object] = {
    "subject": "system:serviceaccount:client:client-writer",
    "prefixes": ["client-exports/out/*"],
    "actions": ["s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:DeleteObject"],
}
_CLIENT: dict[str, object] = {"buckets": ["client-exports"], "policies": {"writer": _WRITER}}
_VALUES = ("--set", "image.localImages=true", "-f", str(REPO / "deploy/values-local.yaml"))


def test_a_clients_declared_bucket_and_policy_are_what_the_hook_converges_on() -> None:
    """The hook makes the bucket as the client's and writes its policy, and the catalog reserves the bucket, so no
    warehouse is created over it. The policy lists `out/` as well as `out/*`: listing the folder itself sends a prefix
    `out/*` does not match."""
    docs = render(*_VALUES, "--set-json", f"objectStore.provisioning.clients={json.dumps({'client': _CLIENT})}")

    hooks = {
        workload: container["args"]
        for workload, name, container in containers(docs)
        if workload.startswith("Job/rask-object-store-provisioning-") and name == "provision"
    }
    assert sorted(hooks) == ["Job/rask-object-store-provisioning-prune-r1", "Job/rask-object-store-provisioning-r1"]
    for args in hooks.values():
        pairs = list(itertools.pairwise(args))
        assert [arg for flag, arg in pairs if flag == "--client-bucket"] == ["client-exports=client"]
        assert "client-exports" not in [arg for flag, arg in pairs if flag == "--bucket"]
        policies = {arg.split("=", 1)[0]: json.loads(arg.split("=", 1)[1]) for flag, arg in pairs if flag == "--policy"}
        assert policies["system:serviceaccount:client:client-writer"] == {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "Objects",
                    "Effect": "Allow",
                    "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                    "Resource": ["arn:aws:s3:::client-exports/out/*"],
                },
                {
                    "Sid": "ListBucket0",
                    "Effect": "Allow",
                    "Action": ["s3:ListBucket"],
                    "Resource": ["arn:aws:s3:::client-exports"],
                    "Condition": {"StringLike": {"s3:prefix": ["out/", "out/*"]}},
                },
            ],
        }
    catalog = next(container for workload, name, container in containers(docs) if workload == "Deployment/rask-catalog" and name == "catalog")
    assert env_of(catalog)["LANCE_RESERVED_BUCKETS"] == "client-exports"


def _client(**changes: object) -> dict[str, object]:
    return {"client": {**_CLIENT, "policies": {"writer": {**_WRITER, **changes}}}}


@pytest.mark.parametrize(
    ("clients", "values", "refusal"),
    [
        pytest.param(
            _client(subject="system:serviceaccount:default:rask-sa-catalog"),
            (),
            'subject "system:serviceaccount:default:rask-sa-catalog" is in the release\'s namespace',
            id="the-lakehouses-own-account",
        ),
        pytest.param({"client": {**_CLIENT, "buckets": ["lance-catalog"]}}, (), 'bucket "lance-catalog" is the lakehouse\'s', id="the-lakehouses-root-bucket"),
        pytest.param(
            _client(prefixes=["acme/*"]), (), 'prefix "acme/*" is not a key pattern in one of the client\'s own buckets', id="a-prefix-outside-its-buckets"
        ),
        pytest.param(
            {"client": _CLIENT, "other": {"buckets": ["client-exports"]}},
            (),
            'bucket "client-exports" is declared by another client',
            id="another-clients-bucket",
        ),
        pytest.param(_client(actions=["s3:*"]), (), "s3:ListMultipartUploadParts", id="an-action-outside-the-vocabulary"),
        pytest.param(
            {"client": _CLIENT},
            ("--set", "objectStore.enabled=false", "--set", "objectStore.externalEndpoint=https://s3.example"),
            "which this release does not provision",
            id="a-release-on-a-platform-store",
        ),
    ],
)
def test_a_client_declared_beyond_its_own_store_objects_is_refused_at_the_render(clients: dict[str, object], values: tuple[str, ...], refusal: str) -> None:
    """A client naming the catalog's account would replace the catalog's policy. A bucket a warehouse holds is unknown to the
    render; the hook refuses that one."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render(
            *_VALUES,
            "--set-json",
            f"objectStore.provisioning.clients={json.dumps(clients)}",
            *values,
        )
    assert refusal in refused.value.stderr
