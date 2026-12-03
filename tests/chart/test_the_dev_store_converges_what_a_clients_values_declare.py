"""The development secret store converges onto what a client's own values file declares in it (XC-230).

The openbao fixture renders each client's entry into documents beside its converge script, and the seed runs that
script against the store. So the gate renders the fixture with a client's values file, runs the rendered script against
a real `bao server -dev`, and reads the store back: what was declared exists, a client's token reaches a leased login
on a real Postgres, and dropping the file removes it all, the issued login included.
"""

import json
import os
import secrets
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg import sql
from pydantic import BaseModel

from tests.chart.chart_render import REPO, render_fixture
from tests.loopback import free_ports
from tests.postgres_server import SUPERUSER, PostgresServer


BAO = shutil.which("bao") or str(REPO / ".localbin" / "bao")
CLIENTS_CONFIG = "rask-openbao-clients"


class Store(BaseModel):
    """A dev-mode store on a loopback port, and the root token that administers it."""

    address: str
    token: str

    def run(self, *args: str, token: str | None = None) -> subprocess.CompletedProcess[str]:
        """One CLI call, answering in JSON (`BAO_FORMAT`: a `-format` flag after a path is sent as data)."""
        env = {**os.environ, "BAO_ADDR": self.address, "BAO_TOKEN": token or self.token, "BAO_FORMAT": "json"}
        return subprocess.run([BAO, *args], capture_output=True, text=True, env=env, check=False)  # noqa: S603

    def answer(self, *args: str, token: str | None = None) -> dict:
        done = self.run(*args, token=token)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def client_mounts(self) -> set[str]:
        return {m for m in self.answer("secrets", "list") if m.startswith("clients/")}

    def client_roles(self) -> set[str]:
        listed = self.run("list", "auth/kubernetes/role")
        # `bao list` answers `{}` and exit 2 where nothing is listed (measured on 2.2.0); any other failure is the store's.
        assert listed.returncode in {0, 2}, listed.stderr
        return {r for r in (json.loads(listed.stdout) if listed.returncode == 0 else []) if r.startswith("client.")}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    if not Path(BAO).exists():
        pytest.fail("no bao binary: `make openbao` exports the fixture's pinned one to .localbin/bao")
    (port,) = free_ports(1)
    token = secrets.token_hex(16)
    log = tmp_path / "bao.log"
    with log.open("w") as out:
        server = subprocess.Popen(  # noqa: S603
            [BAO, "server", "-dev", f"-dev-root-token-id={token}", f"-dev-listen-address=127.0.0.1:{port}"],
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    try:
        store = Store(address=f"http://127.0.0.1:{port}", token=token)
        deadline = time.monotonic() + 30
        while store.run("status").returncode != 0:
            if server.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"bao did not start: {log.read_text()}")
            time.sleep(0.1)
        enabled = store.run("auth", "enable", "kubernetes")
        assert enabled.returncode == 0, enabled.stderr
        yield store
    finally:
        server.terminate()
        server.wait(timeout=10)


def _converge(store: Store, home: Path, *values: str) -> None:
    """Render the fixture with ``values`` and run its converge as the seed does, with the store's root token."""
    (config,) = [d for d in render_fixture("openbao", *values) if d["kind"] == "ConfigMap" and d["metadata"]["name"] == CLIENTS_CONFIG]
    documents = home / "documents"
    shutil.rmtree(documents, ignore_errors=True)
    documents.mkdir(parents=True)
    for name, content in config["data"].items():
        (documents / name).write_text(content)
    (dead,) = free_ports(1)
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{Path(BAO).parent}:{os.environ['PATH']}",
        "BAO_ADDR": store.address,
        "BAO_TOKEN": store.token,
        "STORE_CLIENTS": str(documents),
        "STORE_KUBERNETES_AUTH": "kubernetes",
        "STORE_SERVICE_ADDR": f"http://127.0.0.1:{dead}",
    }
    run = subprocess.run(["sh", str(documents / "clients.sh")], capture_output=True, text=True, env=env, check=False)  # noqa: S603, S607
    assert run.returncode == 0, run.stdout + run.stderr


def _client(postgres: PostgresServer, database: str, issuer: str, logins: tuple[str, ...]) -> dict:
    login = {
        "creationStatements": ["CREATE ROLE \"{{name}}\" LOGIN PASSWORD '{{password}}' VALID UNTIL '{{expiration}}';"],
        "revocationStatements": ['DROP ROLE IF EXISTS "{{name}}";'],
        "defaultTtl": "10m",
    }
    return {
        "namespace": "acme",
        "roles": {"app": {"serviceAccount": "acme-app", "audience": "acme-store", "policies": ["logins"], "tokenTtl": "10m", "tokenMaxTtl": "30m"}},
        "policies": {"logins": {"clients/acme/database/creds/writer": ["read"], "clients/acme/kv/data/main-issuer": ["read"]}},
        "databases": {
            "main": {
                "url": f"postgresql://{{{{username}}}}:{{{{password}}}}@127.0.0.1:{postgres.port}/{database}?sslmode=disable",
                "username": issuer,
                "roles": dict.fromkeys(logins, login),
            }
        },
        "transitKeys": {"sign": {"type": "ed25519"}},
    }


def test_a_clients_values_file_declares_its_store_objects_and_dropping_it_removes_them(store: Store, postgres: PostgresServer, tmp_path: Path) -> None:
    """Closes-when 1 and 2: the client's file creates exactly its role, policy, connection with its logins and transit key,
    its own token is issued a leased login on its Postgres, a login role it stops declaring is deleted with the logins it
    issued, and the next converge without the file removes the rest."""
    issuer, database = f"issuer_{secrets.token_hex(4)}", f"client_{secrets.token_hex(4)}"
    theirs, fewer = tmp_path / "theirs.yaml", tmp_path / "fewer.yaml"
    theirs.write_text(yaml.safe_dump({"clients": {"acme": _client(postgres, database, issuer, ("reader", "writer"))}}))
    fewer.write_text(yaml.safe_dump({"clients": {"acme": _client(postgres, database, issuer, ("reader",))}}))
    admin = psycopg.connect(host="127.0.0.1", port=postgres.port, user=SUPERUSER, dbname="postgres", autocommit=True)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    try:
        _converge(store, tmp_path, "-f", str(theirs))

        assert store.client_mounts() == {"clients/acme/database/", "clients/acme/kv/", "clients/acme/transit/"}
        assert set(store.answer("policy", "list")) == {"client.acme.logins", "default", "root"}
        assert store.client_roles() == {"client.acme.app"}
        role = store.answer("read", "auth/kubernetes/role/client.acme.app")["data"]
        assert (role["bound_service_account_names"], role["bound_service_account_namespaces"], role["audience"]) == (["acme-app"], ["acme"], "acme-store")
        assert (role["token_policies"], role["token_ttl"], role["token_max_ttl"], role["token_no_default_policy"]) == (["client.acme.logins"], 600, 1800, True)
        assert store.answer("read", "clients/acme/transit/keys/sign")["data"]["type"] == "ed25519"

        client = store.answer("token", "create", "-policy=client.acme.logins", "-no-default-policy")["auth"]["client_token"]
        password = store.answer("kv", "get", "clients/acme/kv/main-issuer", token=client)["data"]["data"]["password"]
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN CREATEROLE PASSWORD {}").format(sql.Identifier(issuer), sql.Literal(password)))
        login = store.answer("read", "clients/acme/database/creds/writer", token=client)
        assert login["lease_duration"] == 600
        user = login["data"]["username"]
        with psycopg.connect(host="127.0.0.1", port=postgres.port, user=user, password=login["data"]["password"], dbname=database) as issued:
            assert issued.execute("SELECT current_user").fetchone() == (user,)
        assert "permission denied" in store.run("read", "clients/acme/transit/keys/sign", token=client).stderr

        _converge(store, tmp_path, "-f", str(fewer))

        assert set(store.answer("list", "clients/acme/database/roles")) == {"reader"}
        assert admin.execute("SELECT count(*) FROM pg_roles WHERE rolname = %s", (user,)).fetchone() == (0,)

        _converge(store, tmp_path)

        assert (store.client_mounts(), store.client_roles()) == (set(), set())
        assert set(store.answer("policy", "list")) == {"default", "root"}
    finally:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database)))
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(issuer)))
        admin.close()


@pytest.mark.parametrize(
    ("entry", "refusal"),
    [
        pytest.param({"policies": {"p": {"clients/other/kv/data/x": ["read"]}}}, "outside the client's own paths", id="another-clients-path"),
        pytest.param({"policies": {"p": {"sys/mounts": ["read"]}}}, "outside the client's own paths", id="system-path"),
        pytest.param({"policies": {"p": {"clients/acme*": ["read"]}}}, "outside the client's own paths", id="glob-past-its-prefix"),
        pytest.param({"policies": {"p": {"clients/acme/../other/kv": ["read"]}}}, "outside the client's own paths", id="parent-segment"),
        pytest.param({"policies": {"p": {"clients/acme/kv/data/x": ["sudo"]}}}, 'grants "sudo"', id="sudo"),
        pytest.param({"policies": {"p": {"clients/acme/kv/data/x": ["create"]}}}, "holds the issuer passwords the store keeps", id="a-write-to-the-stores-kv"),
        pytest.param(
            {"roles": {"r": {"serviceAccount": "a", "audience": "x", "policies": ["rask-catalog"]}}}, "no policy of this client's", id="anothers-policy"
        ),
        pytest.param(
            {
                "policies": {"p": {"clients/acme/kv/data/x": ["read"]}},
                "roles": {"r": {"serviceAccount": "a", "audience": "x", "policies": ["p"], "tokenMaxTtl": "2h"}},
            },
            "tokenMaxTtl is 2h, longer than clientBounds.tokenMaxTtl",
            id="token-max-past-the-bound",
        ),
        pytest.param(
            {
                "policies": {"p": {"clients/acme/kv/data/x": ["read"]}},
                "roles": {"r": {"serviceAccount": "a", "audience": "x", "policies": ["p"], "tokenTtl": "61m"}},
            },
            "tokenTtl is 61m, longer than clientBounds.tokenMaxTtl",
            id="token-ttl-past-the-bound",
        ),
        pytest.param(
            {
                "databases": {
                    "main": {
                        "url": "postgresql://{{username}}:{{password}}@db:5432/app",
                        "username": "issuer",
                        "roles": {"w": {"creationStatements": ["x"], "revocationStatements": ["y"], "maxTtl": "2h"}},
                    }
                }
            },
            "maxTtl is 2h, longer than clientBounds.leaseMaxTtl",
            id="lease-past-the-bound",
        ),
        pytest.param({"namespace": "default"}, "is this store's own namespace", id="the-stores-namespace"),
    ],
)
def test_a_client_entry_reaching_past_its_own_names_or_the_bounds_is_refused_at_the_render(entry: dict, refusal: str) -> None:
    """Closes-when 3: a client's entry names only its own paths and policies, and lifetimes within the fixture's bounds."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_fixture("openbao", "--set-json", f"clients={json.dumps({'acme': {'namespace': 'acme'} | entry})}")

    assert refusal in refused.value.stderr, refused.value.stderr
