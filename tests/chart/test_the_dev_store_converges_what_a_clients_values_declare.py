"""The development secret store converges onto what a client's own values file declares in it (XC-230).

The openbao fixture renders each client's entry into documents beside its converge script, and the seed runs that
script against the store. So the gate renders the fixture with a client's values file, runs the rendered script against
a real `bao server -dev`, and reads the store back: what was declared exists, a client's token reaches a leased login
and a rotated static login on a real Postgres, which the engine verifies against the client's own CA, a transit key
rotates as declared, and dropping the file removes it all, the issued login included (XC-231).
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


def _converge(store: Store, home: Path, *values: str) -> subprocess.CompletedProcess[str]:
    """Render the fixture with ``values`` and run its converge as the seed does, with the store's root token.

    The clients' CAs are read from ``home``/cas, where the store's server reads them too, as the pod's two containers
    share the copy ESO keeps."""
    cas = home / "cas"
    cas.mkdir(exist_ok=True)
    (config,) = [
        d for d in render_fixture("openbao", "--set", f"clientCasPath={cas}", *values) if d["kind"] == "ConfigMap" and d["metadata"]["name"] == CLIENTS_CONFIG
    ]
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
        "STORE_CLIENT_CAS": str(cas),
        "STORE_KUBERNETES_AUTH": "kubernetes",
        "STORE_SERVICE_ADDR": f"http://127.0.0.1:{dead}",
    }
    # The seed runs the script under its image's busybox sh, which takes pipefail; the dash of an Ubuntu 26.04 box
    # (0.5.12) refuses it, measured 2026-12-21, so the script runs under bash in POSIX mode wherever the suite runs.
    return subprocess.run(["bash", "--posix", str(documents / "clients.sh")], capture_output=True, text=True, env=env, check=False)  # noqa: S603, S607


def _converged(store: Store, home: Path, *values: str) -> None:
    run = _converge(store, home, *values)
    assert run.returncode == 0, run.stdout + run.stderr


class Acme(BaseModel):
    """What client acme's own Postgres holds for it: a database, the issuer the store logs in as, and a login for good."""

    port: int
    database: str
    issuer: str
    login: str

    def entry(self, logins: tuple[str, ...], *, full: bool, static_login: str | None = None) -> dict:
        """acme's entry: with ``full``, its Postgres verified against its CA, a static role rotating ``static_login`` (its
        own login by default), and a rotated, floored key."""
        login = {
            "creationStatements": ["CREATE ROLE \"{{name}}\" LOGIN PASSWORD '{{password}}' VALID UNTIL '{{expiration}}';"],
            "revocationStatements": ['DROP ROLE IF EXISTS "{{name}}";'],
            "defaultTtl": "10m",
        }
        main = {
            "url": f"postgresql://{{{{username}}}}:{{{{password}}}}@127.0.0.1:{self.port}/{self.database}?sslmode={'verify-full' if full else 'require'}",
            "username": self.issuer,
            "roles": dict.fromkeys(logins, login),
        }
        sign: dict[str, object] = {"type": "ed25519"}
        if full:
            main |= {
                "caFrom": {"secretKeyRef": {"name": "acme-postgres-ca", "key": "ca.crt"}},
                "staticRoles": {"fga": {"username": static_login or self.login, "rotationPeriod": "1h"}},
            }
            sign |= {"autoRotatePeriod": "24h", "minDecryptionVersion": 2}
        return {
            "namespace": "acme",
            "roles": {"app": {"serviceAccount": "acme-app", "audience": "acme-store", "policies": ["logins"], "tokenTtl": "10m", "tokenMaxTtl": "30m"}},
            "policies": {
                "logins": {
                    "clients/acme/database/creds/writer": ["read"],
                    "clients/acme/database/static-creds/fga": ["read"],
                    "clients/acme/kv/data/main-issuer": ["read"],
                }
            },
            "databases": {"main": main},
            "transitKeys": {"sign": sign},
        }


def _connects(port: int, database: str, user: str, password: str) -> bool:
    try:
        with psycopg.connect(host="127.0.0.1", port=port, user=user, password=password, dbname=database, connect_timeout=5) as issued:
            return issued.execute("SELECT current_user").fetchone() == (user,)
    except psycopg.OperationalError:
        return False


def test_a_clients_values_file_declares_its_store_objects_and_dropping_it_removes_them(store: Store, postgres: PostgresServer, tmp_path: Path) -> None:
    """XC-230's closes-when 1 and 2 and XC-231's: the client's file creates exactly its role, policy, connection with its
    logins, static role and transit key; until its CA is copied the pass is reported unconverged; then its own token is
    issued a leased login and a static login on its Postgres, the engine verifying the server against that CA, and the
    static login's password changes only on a rotation; a login role it stops declaring is deleted with the logins it
    issued, a role moved from leased to static, or a static role to another login, is written on the same pass, a CA,
    static role and key rotation it stops declaring are removed, and the next converge without the file
    removes the rest. Each client's CA is copied apart from every other's, so one whose read is not yet granted holds up
    no other."""
    acme = Acme(port=postgres.port, database=f"client_{secrets.token_hex(4)}", issuer=f"issuer_{secrets.token_hex(4)}", login=f"v-fga-{secrets.token_hex(4)}")
    theirs, moved, fewer, other = tmp_path / "theirs.yaml", tmp_path / "moved.yaml", tmp_path / "fewer.yaml", tmp_path / "other.yaml"
    moved_login = f"v-authz-{secrets.token_hex(4)}"
    theirs.write_text(yaml.safe_dump({"clients": {"acme": acme.entry(("reader", "writer"), full=True)}}))
    writer_login = f"v-writer-{secrets.token_hex(4)}"
    moved_entry = acme.entry(("reader",), full=True, static_login=moved_login)
    moved_entry["databases"]["main"]["staticRoles"]["writer"] = {"username": writer_login, "rotationPeriod": "1h"}
    moved.write_text(yaml.safe_dump({"clients": {"acme": moved_entry}}))
    fewer.write_text(yaml.safe_dump({"clients": {"acme": acme.entry(("reader",), full=False)}}))
    other.write_text(yaml.safe_dump({"clients": {"beta": {"namespace": "beta", "policies": {"own": {"clients/beta/kv/data/x": ["read"]}}}}}))
    admin = psycopg.connect(host="127.0.0.1", port=postgres.port, user=SUPERUSER, dbname="postgres", autocommit=True)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(acme.database)))
    try:
        before_the_ca = _converge(store, tmp_path, "-f", str(theirs), "-f", str(other))

        assert before_the_ca.returncode == 1, before_the_ca.stdout + before_the_ca.stderr
        assert "the CA of the connection main of acme has not reached the store" in before_the_ca.stderr
        assert store.client_mounts() == {"clients/acme/database/", "clients/acme/kv/", "clients/acme/transit/"}
        assert set(store.answer("policy", "list")) == {"client.acme.logins", "client.beta.own", "default", "root"}
        assert store.client_roles() == {"client.acme.app"}
        role = store.answer("read", "auth/kubernetes/role/client.acme.app")["data"]
        assert (role["bound_service_account_names"], role["bound_service_account_namespaces"], role["audience"]) == (["acme-app"], ["acme"], "acme-store")
        assert (role["token_policies"], role["token_ttl"], role["token_max_ttl"], role["token_no_default_policy"]) == (["client.acme.logins"], 600, 1800, True)
        connection = store.answer("read", "clients/acme/database/config/main")["data"]["connection_details"]["connection_url"]
        assert connection.endswith(f"?sslmode=verify-full&sslrootcert={tmp_path / 'cas' / 'acme.main.pem'}"), connection
        beta_copies = {"beta": {"namespace": "beta", "databases": {"main": _connection(caFrom={"secretKeyRef": {"name": "beta-ca", "key": "ca.crt"}})}}}
        (tmp_path / "beta.yaml").write_text(yaml.safe_dump({"clients": beta_copies}))
        rendered = render_fixture("openbao", "-f", str(theirs), "-f", str(tmp_path / "beta.yaml"))
        stores = {d["metadata"]["name"]: d["spec"]["provider"]["kubernetes"] for d in rendered if d["kind"] == "SecretStore"}
        copies = {d["metadata"]["name"]: d["spec"] for d in rendered if d["kind"] == "ExternalSecret" and d["metadata"]["name"] != "rask-openbao-root"}
        assert {name: (k["remoteNamespace"], k["auth"]["serviceAccount"]["name"]) for name, k in stores.items()} == {
            "rask-openbao-client-cas-acme": ("acme", "rask-openbao-client-cas-acme"),
            "rask-openbao-client-cas-beta": ("beta", "rask-openbao-client-cas-beta"),
        }
        assert {
            name: (c["secretStoreRef"]["name"], c["target"]["name"], [(e["secretKey"], e["remoteRef"]) for e in c["data"]]) for name, c in copies.items()
        } == {
            "rask-openbao-client-cas-acme": (
                "rask-openbao-client-cas-acme",
                "rask-openbao-client-cas-acme",
                [("acme.main.pem", {"key": "acme-postgres-ca", "property": "ca.crt"})],
            ),
            "rask-openbao-client-cas-beta": (
                "rask-openbao-client-cas-beta",
                "rask-openbao-client-cas-beta",
                [("beta.main.pem", {"key": "beta-ca", "property": "ca.crt"})],
            ),
        }
        (deployment,) = [d for d in rendered if d["kind"] == "Deployment"]
        (mounted,) = [v for v in deployment["spec"]["template"]["spec"]["volumes"] if v["name"] == "client-cas"]
        assert mounted["projected"]["sources"] == [
            {"secret": {"name": "rask-openbao-client-cas-acme", "optional": True}},
            {"secret": {"name": "rask-openbao-client-cas-beta", "optional": True}},
        ]
        (tmp_path / "cas" / "acme.main.pem").write_text(
            "-----BEGIN PRIVATE KEY-----\nMC4CAQ==\n-----END PRIVATE KEY-----\n" + Path(postgres.ca_file).read_text()
        )

        a_key_copied = _converge(store, tmp_path, "-f", str(theirs), "-f", str(other))

        assert a_key_copied.returncode == 1, a_key_copied.stdout + a_key_copied.stderr
        assert "the CA of the connection main of acme holds a private key" in a_key_copied.stderr

        client = store.answer("token", "create", "-policy=client.acme.logins", "-no-default-policy")["auth"]["client_token"]
        password = store.answer("kv", "get", "clients/acme/kv/main-issuer", token=client)["data"]["data"]["password"]
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN CREATEROLE PASSWORD {}").format(sql.Identifier(acme.issuer), sql.Literal(password)))
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(acme.login)))
        admin.execute(sql.SQL("GRANT {} TO {} WITH ADMIN OPTION").format(sql.Identifier(acme.login), sql.Identifier(acme.issuer)))
        shutil.copyfile(postgres.ca_file, tmp_path / "cas" / "acme.main.pem")
        rotated = store.run("write", "-f", "clients/acme/transit/keys/sign/rotate")
        assert rotated.returncode == 0, rotated.stderr

        _converged(store, tmp_path, "-f", str(theirs), "-f", str(other))

        key = store.answer("read", "clients/acme/transit/keys/sign")["data"]
        assert (key["type"], key["auto_rotate_period"], key["min_decryption_version"]) == ("ed25519", 86400, 2)
        login = store.answer("read", "clients/acme/database/creds/writer", token=client)
        assert login["lease_duration"] == 600
        user = login["data"]["username"]
        assert _connects(acme.port, acme.database, user, login["data"]["password"])
        assert "permission denied" in store.run("read", "clients/acme/transit/keys/sign", token=client).stderr
        static = store.answer("read", "clients/acme/database/static-creds/fga", token=client)["data"]
        assert (static["username"], static["rotation_period"]) == (acme.login, 3600)
        assert _connects(acme.port, acme.database, acme.login, static["password"])
        beta = store.answer("token", "create", "-policy=client.beta.own", "-no-default-policy")["auth"]["client_token"]
        assert "permission denied" in store.run("read", "clients/acme/database/static-creds/fga", token=beta).stderr

        _converged(store, tmp_path, "-f", str(theirs), "-f", str(other))

        assert store.answer("read", "clients/acme/database/static-creds/fga", token=client)["data"]["password"] == static["password"]
        rotation = store.run("write", "-f", "clients/acme/database/rotate-role/fga")
        assert rotation.returncode == 0, rotation.stderr
        new = store.answer("read", "clients/acme/database/static-creds/fga", token=client)["data"]["password"]
        assert (
            new != static["password"],
            _connects(acme.port, acme.database, acme.login, static["password"]),
            _connects(acme.port, acme.database, acme.login, new),
        ) == (
            True,
            False,
            True,
        )

        admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(moved_login)))
        admin.execute(sql.SQL("GRANT {} TO {} WITH ADMIN OPTION").format(sql.Identifier(moved_login), sql.Identifier(acme.issuer)))

        admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(writer_login)))
        admin.execute(sql.SQL("GRANT {} TO {} WITH ADMIN OPTION").format(sql.Identifier(writer_login), sql.Identifier(acme.issuer)))

        _converged(store, tmp_path, "-f", str(moved), "-f", str(other))

        assert store.answer("read", "clients/acme/database/static-creds/writer")["data"]["username"] == writer_login

        static = store.answer("read", "clients/acme/database/static-creds/fga", token=client)["data"]
        assert static["username"] == moved_login
        assert _connects(acme.port, acme.database, moved_login, static["password"])

        _converged(store, tmp_path, "-f", str(fewer))

        assert set(store.answer("list", "clients/acme/database/roles")) == {"reader"}
        assert admin.execute("SELECT count(*) FROM pg_roles WHERE rolname = %s", (user,)).fetchone() == (0,)
        assert store.run("list", "clients/acme/database/static-roles").stdout.strip() == "{}"
        assert admin.execute("SELECT count(*) FROM pg_roles WHERE rolname = %s", (acme.login,)).fetchone() == (1,)
        connection = store.answer("read", "clients/acme/database/config/main")["data"]["connection_details"]["connection_url"]
        assert connection.endswith("?sslmode=require"), connection
        key = store.answer("read", "clients/acme/transit/keys/sign")["data"]
        assert (key["auto_rotate_period"], key["min_decryption_version"]) == (0, 1)

        _converged(store, tmp_path)

        assert (store.client_mounts(), store.client_roles()) == (set(), set())
        assert set(store.answer("policy", "list")) == {"default", "root"}
    finally:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(acme.database)))
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(acme.login)))
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(moved_login)))
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(writer_login)))
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(acme.issuer)))
        admin.close()


def _connection(**fields: object) -> dict:
    """A connection the render accepts, with ``fields`` laid over it."""
    return {
        "url": "postgresql://{{username}}:{{password}}@db:5432/app?sslmode=verify-full",
        "username": "issuer",
        "roles": {"w": {"creationStatements": ["x"], "revocationStatements": ["y"]}},
    } | fields


@pytest.mark.parametrize(
    ("entry", "refusal"),
    [
        pytest.param({"policies": {"p": {"clients/other/kv/data/x": ["read"]}}}, "outside the client's own paths", id="another-clients-path"),
        pytest.param({"policies": {"p": {"sys/mounts": ["read"]}}}, "outside the client's own paths", id="system-path"),
        pytest.param({"policies": {"p": {"clients/acme*": ["read"]}}}, "outside the client's own paths", id="glob-past-its-prefix"),
        pytest.param({"policies": {"p": {"clients/acme/../other/kv": ["read"]}}}, "outside the client's own paths", id="parent-segment"),
        pytest.param({"policies": {"p": {"clients/acme/kv/data/x": ["sudo"]}}}, 'grants "sudo"', id="sudo"),
        pytest.param({"policies": {"p": {"clients/acme/kv/data/x": ["create"]}}}, "the store alone writes an engine's config", id="a-write-to-the-stores-kv"),
        pytest.param(
            {"policies": {"p": {"clients/acme/database/config/main": ["update"]}}},
            "the store alone writes an engine's config",
            id="a-write-to-its-engines-config",
        ),
        pytest.param({"policies": {"p": {"clients/acme/*": ["update"]}}}, "the store alone writes an engine's config", id="a-write-on-a-glob-over-its-engines"),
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
        pytest.param(
            {
                "databases": {
                    "main": _connection(
                        url="postgresql://{{username}}:{{password}}@db:5432/app?sslmode=require", caFrom={"secretKeyRef": {"name": "ca", "key": "ca.crt"}}
                    )
                }
            },
            "carries sslmode=verify-full",
            id="a-ca-without-verify-full",
        ),
        pytest.param(
            {"databases": {"main": _connection(url="postgresql://{{username}}:{{password}}@db:5432/app?sslmode=verify-full&sslrootcer%74=/run/x")}},
            "carries only key=value pairs",
            id="an-encoded-key",
        ),
        pytest.param(
            {"databases": {"main": _connection(url="postgresql://{{username}}:{{password}}@db:5432/app?sslmode=verify-full&sslkey=client.key")}},
            "is not a key a client's URL carries",
            id="a-file-on-the-store",
        ),
        pytest.param(
            {"databases": {"main": _connection(url="postgresql://{{username}}:{{password}}@db:5432/app?sslmode=disable&sslmode=verify-full")}},
            "is named twice",
            id="a-key-named-twice",
        ),
        pytest.param(
            {"databases": {"main": _connection(staticRoles={"fga": {"username": "issuer"}})}},
            "is the issuer the store logs in as",
            id="a-static-role-rotating-the-issuer",
        ),
        pytest.param(
            {"databases": {"main": _connection(staticRoles={"w": {"username": "fga"}})}},
            "roles and static roles are one namespace",
            id="a-static-role-named-as-a-role",
        ),
        pytest.param(
            {"databases": {"main": _connection(staticRoles={"fga": {"username": "fga", "rotationPeriod": "4s"}})}},
            "no faster than every 5s",
            id="a-rotation-under-the-floor",
        ),
        pytest.param({"transitKeys": {"k": {"type": "ed25519", "autoRotatePeriod": "30m"}}}, "no faster than every hour", id="a-key-rotation-under-an-hour"),
        pytest.param({"transitKeys": {"k": {"type": "ed25519", "minDecryptionVersion": 0}}}, "a positive whole number", id="a-floor-of-zero"),
    ],
)
def test_a_client_entry_reaching_past_its_own_names_or_the_bounds_is_refused_at_the_render(entry: dict, refusal: str) -> None:
    """Closes-when 3: a client's entry names only its own paths and policies, and lifetimes within the fixture's bounds."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_fixture("openbao", "--set-json", f"clients={json.dumps({'acme': {'namespace': 'acme'} | entry})}")

    assert refusal in refused.value.stderr, refused.value.stderr


def test_two_clients_naming_one_namespace_are_refused_at_the_render() -> None:
    """A namespace's ServiceAccounts and Secrets are one client's: a second entry naming it would bind them to its own
    policies, and read a CA the first client granted."""
    clients = {"acme": {"namespace": "shared"}, "beta": {"namespace": "shared"}}
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_fixture("openbao", "--set-json", f"clients={json.dumps(clients)}")

    assert 'clients.acme.namespace: "shared" is client beta\'s too' in refused.value.stderr, refused.value.stderr
