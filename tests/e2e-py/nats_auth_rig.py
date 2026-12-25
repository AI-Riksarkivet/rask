"""A real NATS cluster with authentication on, the signer that lets pods in, and clients to drive through it.

A session user is a service: its pod presents its ServiceAccount token, and the signer grants it a session that ends
after a while and allows only that user's subjects. A static user has a NATS key of its own in a creds file.

Print no seed or token. The brokers' trace logs hold the static users' JWTs, so quote no trace line in a failure.
"""

import asyncio
import base64
import contextlib
import datetime
import ipaddress
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Self

import nats
import nkeys
from bus import publish_stored
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from nats.errors import NoRespondersError
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr

from lakehouse.events.bus import BusSettings
from lakehouse.events.signing import SigningKey
from tests.chart.chart_render import bus_sessions, containers, env_of, nats_users
from tests.loopback import free_ports


if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from nats.aio.client import Client as NatsClient
    from nats.js.api import PubAck


#: The directory with the binaries (`nsc`, `nats-server`, `bus-signer`, `job/nats`, `box/nats`) and `images.json`.
TOOLS_ENV = "RASK_NATS_AUTH_TOOLS"
#: The values file that holds the users under `nats.auth.users`; the chart's own when unset.
VALUES_ENV = "RASK_NATS_AUTH_VALUES"

_OPERATOR = "rask-test"
_ACCOUNT = "APP"
_AUTH = "AUTH"
_CREDS_JWT = re.compile(r"-----BEGIN NATS USER JWT-----\s+(\S+)\s+------END NATS USER JWT------")
_CREDS_SEED = re.compile(r"-----BEGIN USER NKEY SEED-----\s+(\S+)\s+------END USER NKEY SEED------")
_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
#: Who a client is in the broker's log: a static user by its public key (`jwt:U…`), and a session by its user's name
#: (`user:<name>`), since its key is new for each connection.
_WHO = r'"[^"]*/(?:jwt:(U[A-Z2-7]+)|user:([^"]+))"'
#: `[TRC] <addr> - cid:7 - "<lang:version:name>" - "<account>/APP/<who>" - <<- [PUB <subject> ...]`: a client's own op.
_CLIENT_OP = re.compile(rf'cid:(\d+) - (?:"([^"]*)" - )?{_WHO} - <<- \[(PUB|HPUB|SUB) (\S+)')
#: The stream Job's rendered script names the bus it dials on its first line, `S="<url>"`.
_JOB_BUS = re.compile(r'S="((?:nats|tls)://[^"]+)"')
#: `[ERR] <addr> - cid:7 - "<name>" - "<account>/APP/<who>" - Publish Violation - Subject "<subject>"`.
_VIOLATION = re.compile(rf'\[ERR\] .*?cid:(\d+) - (?:"([^"]*)" - )?{_WHO} - (Publish|Subscription) Violation - Subject "([^"]+)"')
#: A signer's subscription to the servers' authorization requests, as the broker traces it.
_SIGNER_SUBSCRIBED = "<<- [SUB $SYS.REQ.USER.AUTH bus-signer"

#: The namespace `helm template` renders into when it is given none.
NAMESPACE: Final = "default"
#: Names a CA for the bus, so that the chart gives every pod and the stream Job a CA file.
RENDER_ARGS: Final = ("--set", "nats.ca.configMap=rask-nats-ca")


def service_account(name: str) -> str:
    """The username Kubernetes gives a ServiceAccount of the release's namespace."""
    return f"system:serviceaccount:{NAMESPACE}:{name}"


class Tools(BaseModel):
    """The binaries the rig runs, and the image each came from."""

    model_config = ConfigDict(frozen=True)

    nsc: Path
    nats_server: Path
    signer: Path
    #: The stream Job's nats CLI, alone in its directory, which goes on the Job's PATH.
    job_cli: Path
    #: The nats CLI of the nats-box image, which an operator uses.
    box_cli: Path
    images: dict[str, str]

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        """Read the directory that `RASK_NATS_AUTH_TOOLS` names.

        Raises:
            LookupError: The variable is unset, or a binary is missing.
        """
        root = environ.get(TOOLS_ENV)
        if not root:
            raise LookupError(f"{TOOLS_ENV} is unset: this suite runs from `dagger call nats-auth`, which provides the binaries")
        base = Path(root)
        tools = cls(
            nsc=base / "nsc",
            nats_server=base / "nats-server",
            signer=base / "bus-signer",
            job_cli=base / "job" / "nats",
            box_cli=base / "box" / "nats",
            images=json.loads((base / "images.json").read_text()),
        )
        missing = [str(p) for p in (tools.nsc, tools.nats_server, tools.signer, tools.job_cli, tools.box_cli) if not p.is_file()]
        if missing:
            raise LookupError(f"{TOOLS_ENV}={root} lacks {missing}")
        return tools


class Permissions(BaseModel):
    """The subjects one user may publish and subscribe to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    publish: tuple[str, ...] = ()
    subscribe: tuple[str, ...] = ()

    @property
    def inbox(self) -> str:
        """The prefix this user's replies arrive under: its own `_INBOX_<user>`, or `_INBOX` if it has none."""
        inboxes = {subject.removesuffix(".>") for subject in self.subscribe if subject.startswith("_INBOX") and subject.endswith(".>")}
        (inbox,) = inboxes - {"_INBOX"} or inboxes
        return inbox


class SessionUser(BaseModel):
    """One session user in the table the signer reads."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    service_account: str = Field(alias="serviceAccount")
    publish: tuple[str, ...]
    subscribe: tuple[str, ...]

    def permissions(self) -> Permissions:
        return Permissions(publish=self.publish, subscribe=self.subscribe)


class PermissionTable(BaseModel):
    """The signer's `permissions.json`."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    #: The audience a pod's token must be issued for.
    audience: str
    session_seconds: int = Field(alias="sessionSeconds")
    users: dict[str, SessionUser]

    def as_json(self) -> str:
        return self.model_dump_json(by_alias=True)


def bus_users(docs: tuple[dict[str, Any], ...]) -> tuple[PermissionTable, dict[str, Permissions]]:
    """The rendered chart's permission table for session users, and the permissions of its static users.

    Raises:
        LookupError: The chart rendered no permission table.
    """
    table = bus_sessions(docs)
    if not table:
        raise LookupError("the render holds no <release>-nats-permissions table")
    static = {user: Permissions(publish=tuple(sorted(pub)), subscribe=tuple(sorted(sub))) for user, (pub, sub) in nats_users(docs).items()}
    return PermissionTable.model_validate(table), static


def _stream_job_environment(docs: tuple[dict[str, Any], ...], token: Path, ca: Path, home: Path) -> dict[str, str]:
    """The environment the chart gives the stream Job, with the paths of its files replaced by the rig's own.

    Raises:
        LookupError: The Job names a file the rig does not have.
    """
    job = next(env_of(c) for workload, _, c in containers(docs) if workload.startswith("Job/") and "-nats-stream-r" in workload)
    service = next(env_of(c) for _, _, c in containers(docs) if "RASK_BUS_TOKEN_FILE" in env_of(c))
    files = {service["RASK_BUS_TOKEN_FILE"]: str(token), service.get("RASK_BUS_CA_FILE", ""): str(ca)}
    environment = {}
    for name, value in job.items():
        if name == "HOME":
            environment[name] = str(home)
        elif value in files:
            environment[name] = files[value]
        elif value.startswith("/"):
            raise LookupError(f"the stream Job names {value} in {name}, which the rig has no stand-in for")
        else:
            environment[name] = value
    return environment


class Credential(BaseModel):
    """One static user's JWT and seed, from its creds file."""

    model_config = ConfigDict(frozen=True)

    user: str
    public_key: str
    jwt: str
    creds_file: Path
    _seed: str = PrivateAttr()

    @classmethod
    def from_creds(cls, user: str, creds_file: Path) -> Self:
        text = creds_file.read_text()
        jwt_match, seed_match = _CREDS_JWT.search(text), _CREDS_SEED.search(text)
        if jwt_match is None or seed_match is None:
            raise ValueError(f"{creds_file} is not an nsc creds file")
        key = SigningKey.from_seed(seed_match.group(1))
        credential = cls(user=user, public_key=key.public_nkey, jwt=jwt_match.group(1), creds_file=creds_file)
        credential._seed = seed_match.group(1)
        return credential

    def jwt_bytes(self) -> bytes:
        """nats-py's `user_jwt_cb`."""
        return self.jwt.encode()

    def sign_nonce(self, nonce: str) -> bytes:
        """nats-py's `signature_cb`: the server's nonce signed with the user's seed."""
        return base64.b64encode(SigningKey.from_seed(self._seed).sign(nonce.encode()))

    def options(self) -> dict[str, Any]:
        """The arguments to `nats.connect` for this user."""
        return {"user_jwt_cb": self.jwt_bytes, "signature_cb": self.sign_nonce}


class Session(BaseModel):
    """What a session user's client connects with: its pod's token."""

    model_config = ConfigDict(frozen=True)

    user: str
    token: SecretStr

    def options(self) -> dict[str, Any]:
        """The arguments to `nats.connect` for this user. The connection's name tells the signer which user it asks to be."""
        return {"token": self.token.get_secret_value(), "name": self.user}


type Presenting = Credential | Session


class Pki(BaseModel):
    """The run's own CA, and the one certificate that every server and every `Link` serves."""

    model_config = ConfigDict(frozen=True)

    ca: Path
    cert: Path
    key: Path

    @classmethod
    def make(cls, home: Path) -> Self:
        """Write a CA and a certificate for 127.0.0.1 under `home`.

        Since Python 3.13 the default TLS context refuses a CA without key usage or an issuer link, so both carry them.
        """
        home.mkdir(parents=True)
        now = datetime.datetime.now(datetime.UTC)
        ca_key, server_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"rask-test-ca-{secrets.token_hex(4)}")])
        since, until = now - datetime.timedelta(minutes=5), now + datetime.timedelta(days=1)
        ca = (
            x509.CertificateBuilder(
                subject_name=ca_name, issuer_name=ca_name, public_key=ca_key.public_key(), serial_number=1, not_valid_before=since, not_valid_after=until
            )
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)  # noqa: FBT003 — x509's positional flags
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        server = (
            x509.CertificateBuilder(
                subject_name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "nats")]),
                issuer_name=ca_name,
                public_key=server_key.public_key(),
                serial_number=2,
                not_valid_before=since,
                not_valid_after=until,
            )
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        pem = serialization.Encoding.PEM
        made = cls(ca=home / "ca.crt", cert=home / "server.crt", key=home / "server.key")
        made.ca.write_bytes(ca.public_bytes(pem))
        made.cert.write_bytes(server.public_bytes(pem))
        made.key.write_bytes(server_key.private_bytes(pem, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
        made.key.chmod(0o600)
        return made

    def trust(self) -> ssl.SSLContext:
        """A client's verification of the bus's certificate against this CA."""
        return ssl.create_default_context(cafile=str(self.ca))

    def serving(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(self.cert), str(self.key))
        return context


def _account_key() -> tuple[str, str]:
    """The seed and the public key of a new account key."""
    seed = nkeys.encode_seed(os.urandom(32), nkeys.PREFIX_BYTE_ACCOUNT)
    return seed.decode(), nkeys.from_seed(bytearray(seed)).public_key.decode()


class Mint(BaseModel):
    """The keys and accounts that the servers and the signers are given, which nsc keeps in `home`."""

    model_config = ConfigDict(frozen=True)

    nsc: Path
    home: Path
    resolver_conf: str
    credentials: dict[str, Credential]
    #: The user that pushes an account's new JWT to the servers.
    system: Credential
    #: The creds file the signers connect with.
    callout: Path
    #: The seed file the signers sign their answers to the servers with.
    issuer_seed: Path
    #: A directory with one seed file per session user, named after the user.
    keys: Path
    #: The JWT of a user that may do nothing, which the servers assume for a client that presents none.
    sentinel: str
    app_account: str
    auth_account: str
    #: The public key of each session user's signing key. A session signed with it may do only what that key's scope allows.
    scoped: dict[str, str]

    def user_of(self, who: str) -> str:
        """The user that the broker's log calls `who`."""
        if who.startswith("user:"):
            return who.removeprefix("user:")
        return next((c.user for c in self.credentials.values() if c.public_key == who), who)

    def who(self, user: str) -> str:
        """What the broker's log calls `user`; the inverse of `user_of`."""
        return self.credentials[user].public_key if user in self.credentials else f"user:{user}"

    def scope(self, user: str, was: Permissions, permissions: Permissions) -> None:
        """Change what `user`'s signing key allows from `was` to `permissions`, keeping the key.

        Raises:
            RuntimeError: nsc refused the edit.
        """
        dropped = [arg for subject in sorted({*was.publish, *was.subscribe}) for arg in ("--rm", subject)]
        if dropped:
            _nsc(self.nsc, self.home, "edit", "signing-key", "--account", _ACCOUNT, "--sk", self.scoped[user], *dropped)
        _nsc(self.nsc, self.home, "edit", "signing-key", "--account", _ACCOUNT, "--sk", self.scoped[user], "--role", user, *_grants(permissions))

    def withdraw(self, user: str) -> None:
        """Remove `user`'s signing key from the APP account.

        Raises:
            RuntimeError: nsc refused the edit.
        """
        _nsc(self.nsc, self.home, "edit", "account", "--name", _ACCOUNT, "--rm-sk", self.scoped[user])

    def app_jwt(self) -> str:
        """The APP account's current JWT."""
        found = _JWT.search(_nsc(self.nsc, self.home, "describe", "account", _ACCOUNT, "--raw"))
        if found is None:
            raise RuntimeError("nsc describes APP without its JWT")
        return found.group(0)


def mint(nsc: Path, static: dict[str, Permissions], sessions: dict[str, Permissions], home: Path, keys: Path) -> Mint:
    """Make the accounts and keys: APP, which every bus user belongs to, and AUTH, which the signers answer for.

    Raises:
        RuntimeError: An nsc command failed. Its message holds no seed.
    """
    _nsc(nsc, home, "add", "operator", "--name", _OPERATOR, "--sys")
    _nsc(nsc, home, "add", "account", "--name", _ACCOUNT)
    _nsc(nsc, home, "edit", "account", "--name", _ACCOUNT, "--js-disk-storage", "512M", "--js-mem-storage", "64M")
    credentials = {user: _issue(nsc, home, _ACCOUNT, user, _grants(permissions)) for user, permissions in static.items()}
    keys.mkdir(parents=True)
    scoped: dict[str, str] = {}
    for user, permissions in sessions.items():
        seed, public = _account_key()
        (keys / user).write_text(seed)
        (keys / user).chmod(0o600)
        _nsc(nsc, home, "edit", "account", "--name", _ACCOUNT, "--sk", public)
        _nsc(nsc, home, "edit", "signing-key", "--account", _ACCOUNT, "--sk", public, "--role", user, *_grants(permissions))
        scoped[user] = public
    _nsc(nsc, home, "add", "account", "--name", _AUTH)
    issuer, issuer_public = _account_key()
    issuer_seed = keys.parent / "issuer.seed"
    issuer_seed.write_text(issuer)
    issuer_seed.chmod(0o600)
    _nsc(nsc, home, "edit", "account", "--name", _AUTH, "--sk", issuer_public)
    callout = _issue(nsc, home, _AUTH, "callout", [])
    sentinel_user = _issue(nsc, home, _AUTH, "sentinel", ["--bearer", "--deny-pubsub", ">"])
    app_account = json.loads(_nsc(nsc, home, "describe", "account", _ACCOUNT, "--json"))["sub"]
    auth_account = json.loads(_nsc(nsc, home, "describe", "account", _AUTH, "--json"))["sub"]
    _nsc(nsc, home, "edit", "authcallout", "--account", _AUTH, "--auth-user", callout.public_key, "--allowed-account", app_account)
    return Mint(
        nsc=nsc,
        home=home,
        resolver_conf=_nsc(nsc, home, "generate", "config", "--mem-resolver", "--sys-account", "SYS"),
        credentials=credentials,
        system=Credential.from_creds("sys", home / "creds" / _OPERATOR / "SYS" / "sys.creds"),
        callout=callout.creds_file,
        issuer_seed=issuer_seed,
        keys=keys,
        sentinel=sentinel_user.jwt,
        app_account=app_account,
        auth_account=auth_account,
        scoped=scoped,
    )


def _grants(permissions: Permissions) -> list[str]:
    return [arg for subject in permissions.publish for arg in ("--allow-pub", subject)] + [
        arg for subject in permissions.subscribe for arg in ("--allow-sub", subject)
    ]


def _issue(nsc: Path, home: Path, account: str, user: str, args: list[str]) -> Credential:
    _nsc(nsc, home, "add", "user", "--account", account, "--name", user, *args)
    return Credential.from_creds(user, home / "creds" / _OPERATOR / account / f"{user}.creds")


def _nsc(nsc: Path, home: Path, *args: str) -> str:
    done = subprocess.run([str(nsc), "-H", str(home), *args], capture_output=True, text=True, check=False)  # noqa: S603
    if done.returncode:
        raise RuntimeError(f"nsc {' '.join(args[:2])} failed: {done.stderr.strip()[-400:]}")
    return done.stdout


#: The NATS fixture's cluster size, which is also the number of copies the chart asks for of each stream.
_NODES = 3

_LOG_END_LINES = 30

#: How long Kubernetes waits before a failed Job's second and third run. The stream Job needs a wait of this length:
#: after a server's route to the others comes back, a stream copied to every server is refused ("peer offline") for up to
#: 10 s (nats-server 2.15.2).
JOB_BACKOFF: Final = (10.0, 20.0)


class Broker:
    """A cluster of NATS servers, so that each stream has a copy on every server, as when deployed.

    Do not reduce it to one server. A put that expects its subject to be empty is refused with 10164 while another put
    for that subject is still being copied, and with 10071 afterwards. One server only ever answers 10071.

    Every client connects to the first server, and `no_advertise` hides the others from it, so a `Link` in front of that
    server can cut it off. The traffic between the servers is neither encrypted nor authenticated here.
    """

    def __init__(self, server: Path, mint: Mint, pki: Pki, workdir: Path) -> None:
        self._server, self._mint, self.pki, self._dir = server, mint, pki, workdir
        self._processes: list[subprocess.Popen[bytes]] = []
        ports = free_ports(2 * _NODES)
        self._ports, self._routes = ports[:_NODES], ports[_NODES:]
        self.port = self._ports[0]
        self.url = f"tls://127.0.0.1:{self.port}"

    def start(self, timeout: float = 30.0) -> None:
        """Start every server, and return once each knows the JetStream metadata leader, when streams can be declared.

        Raises:
            RuntimeError: A server exited first.
            TimeoutError: A server knew no leader within `timeout` seconds.
        """
        self._dir.mkdir(parents=True)
        routes = ", ".join(f"nats://127.0.0.1:{route}" for route in self._routes)
        for node, (port, route) in enumerate(zip(self._ports, self._routes, strict=True)):
            home = self._node_dir(node)
            home.mkdir()
            (home / "resolver.conf").write_text(self._mint.resolver_conf)
            (home / "server.conf").write_text(
                f"listen: 127.0.0.1:{port}\n"
                f"server_name: rask-test-{node}\n"
                f'tls: {{ cert_file: "{self.pki.cert}", key_file: "{self.pki.key}", timeout: 5, handshake_first: auto }}\n'
                f"default_sentinel: {self._mint.sentinel}\n"
                f'jetstream: {{ store_dir: "{home / "js"}", max_file_store: 1G, max_memory_store: 64M }}\n'
                f"cluster: {{ name: rask-test, listen: 127.0.0.1:{route}, routes: [{routes}], no_advertise: true }}\n"
                "trace: true\n"
                "logtime: true\n"
                "include resolver.conf\n"
            )
            with (home / "nats-server.log").open("wb") as log:
                self._processes.append(subprocess.Popen([str(self._server), "-c", str(home / "server.conf")], stdout=log, stderr=subprocess.STDOUT))  # noqa: S603
        deadline = time.monotonic() + timeout
        while waiting := [node for node in range(_NODES) if "metadata leader" not in self._log(node)]:
            if exited := [node for node, process in enumerate(self._processes) if process.poll() is not None]:
                raise RuntimeError(f"a server exited before the cluster elected a JetStream metadata leader:\n{self._log_ends(exited)}")
            if time.monotonic() > deadline:
                raise TimeoutError(f"the cluster elected no JetStream metadata leader within {timeout} s:\n{self._log_ends(waiting)}")
            time.sleep(0.1)

    def stop(self) -> None:
        running = [process for process in self._processes if process.poll() is None]
        for process in running:
            process.terminate()
        for process in running:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    async def push(self, account: str, jwt: str, within: float = 10.0) -> list[str]:
        """Give every server `account`'s new JWT.

        Returns:
            A line for each server that refused it, and one for how many did not answer.
        """
        client = await nats.connect(self.url, tls=self.pki.trust(), name="rig-system", allow_reconnect=False, connect_timeout=5, **self._mint.system.options())
        try:
            inbox = client.new_inbox()
            answers = await client.subscribe(inbox)
            await client.publish(f"$SYS.REQ.ACCOUNT.{account}.CLAIMS.UPDATE", jwt.encode(), reply=inbox)
            taken: set[str] = set()
            refused: list[str] = []
            deadline = asyncio.get_running_loop().time() + within
            while len(taken) + len(refused) < _NODES and (left := deadline - asyncio.get_running_loop().time()) > 0:
                try:
                    reply = json.loads((await answers.next_msg(timeout=left)).data)
                except TimeoutError:
                    break
                server = (reply.get("server") or {}).get("name", "?")
                if reply.get("error"):
                    refused.append(f"{server}: {reply['error']}")
                else:
                    taken.add(server)
        finally:
            await client.close()
        unheard = _NODES - len(taken) - len(refused)
        return refused + ([f"{unheard} servers did not answer"] if unheard else [])

    def log_text(self) -> str:
        """Every server's log, one after the other. It holds traces with JWTs, so do not print it."""
        return "".join(self._log(node) for node in range(_NODES))

    def log_ends(self) -> str:
        """Each server's state and the end of its log without the traces, for a failure's message."""
        return self._log_ends(list(range(_NODES)))

    def _node_dir(self, node: int) -> Path:
        return self._dir / f"node-{node}"

    def _log_ends(self, nodes: list[int]) -> str:
        ends = []
        for node in nodes:
            code = self._processes[node].poll()
            state = "still running" if code is None else f"exit code {code}"
            said = [line for line in self._log(node).splitlines() if " [TRC] " not in line]
            ends.append("\n".join([f"rask-test-{node} ({state}):", *said[-_LOG_END_LINES:]]))
        return "\n".join(ends)

    def _log(self, node: int) -> str:
        path = self._node_dir(node) / "nats-server.log"
        return path.read_text(errors="replace") if path.exists() else ""


class Reviewer:
    """A stand-in for Kubernetes' TokenReview API, which the signers ask whose token they were shown.

    It accepts only tokens it issued itself, for the bus's audience, and counts the ones it accepted.
    """

    def __init__(self, audience: str, home: Path) -> None:
        self.audience = audience
        #: The token the signers themselves must present to ask for a review.
        self.bearer_file = home / "reviewer-bearer"
        home.mkdir(parents=True, exist_ok=True)
        self.bearer_file.write_text(secrets.token_urlsafe(32))
        self._issued: dict[str, str] = {}
        self._reviewed: list[str] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("the reviewer has not started")
        return f"http://127.0.0.1:{self._server.server_address[1]}/apis/authentication.k8s.io/v1/tokenreviews"

    def issue(self, service_account: str) -> str:
        """A new token for `service_account`."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._issued[token] = service_account
        return token

    def tokens(self) -> list[str]:
        """Every token issued so far."""
        with self._lock:
            return list(self._issued)

    def reviewed(self, service_account: str) -> int:
        """How many reviews accepted a token of `service_account`."""
        with self._lock:
            return sum(1 for token in self._reviewed if self._issued[token] == service_account)

    def reviews_of(self, token: str) -> int:
        """How many reviews accepted `token`."""
        with self._lock:
            return self._reviewed.count(token)

    def start(self) -> None:
        reviewer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 — http.server's name for a POST
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                if self.headers.get("Authorization") != f"Bearer {reviewer.bearer_file.read_text()}":
                    self._answer(401, {"kind": "Status", "status": "Failure", "reason": "Unauthorized"})
                    return
                spec = body.get("spec") or {}
                self._answer(201, {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview", "status": reviewer.review(spec)})

            def _answer(self, code: int, body: dict[str, Any]) -> None:
                text = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(text)))
                self.end_headers()
                self.wfile.write(text)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — http.server's parameter name
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self._server.serve_forever, name="token-review", daemon=True).start()

    def review(self, spec: Mapping[str, Any]) -> dict[str, Any]:
        """The `status` of a TokenReview with this `spec`."""
        with self._lock:
            token = str(spec.get("token", ""))
            account = self._issued.get(token)
            if account is None or self.audience not in (spec.get("audiences") or []):
                return {"authenticated": False, "error": "token not issued for this audience"}
            self._reviewed.append(token)
        return {"authenticated": True, "user": {"username": account}, "audiences": [self.audience]}

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class Decision(BaseModel):
    """One line a signer logged when it granted or refused a session."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    event: str
    user: str = ""
    service_account: str = ""
    reason: str = ""


class Signers:
    """The `bus-signer` processes that decide for the servers whether a pod gets a session.

    They share the requests, read the permission table again whenever it changes, and ask the `Reviewer` about each token.
    """

    def __init__(self, binary: Path, mint: Mint, broker: Broker, reviewer: Reviewer, table: PermissionTable, home: Path, count: int = 2) -> None:
        self._binary, self._mint, self._broker, self._reviewer, self._home, self._count = binary, mint, broker, reviewer, home, count
        self.table_file = home / "permissions.json"
        self._processes: list[subprocess.Popen[bytes]] = []
        home.mkdir(parents=True, exist_ok=True)
        self.write(table)
        self.table = table

    def write(self, table: PermissionTable) -> None:
        """Replace the signers' table in one step, so that they never read half of one."""
        staged = self.table_file.with_suffix(".staged")
        staged.write_text(table.as_json())
        os.replace(staged, self.table_file)
        self.table = table

    def start(self, timeout: float = 20.0) -> None:
        """Start the signers, and return once each has subscribed to the servers' authorization requests.

        Raises:
            RuntimeError: A signer exited first.
            TimeoutError: Not every signer subscribed within `timeout` seconds.
        """
        before = self._broker.log_text().count(_SIGNER_SUBSCRIBED)
        accounts = {"auth": self._mint.auth_account, "app": self._mint.app_account}
        for account, public in accounts.items():
            (self._home / f"{account}_account").write_text(public)
        argv = [
            *(str(self._binary), "--url", self._broker.url, "--creds", str(self._mint.callout), "--ca", str(self._broker.pki.ca)),
            *("--issuer-seed", str(self._mint.issuer_seed)),
            *("--auth-account-file", str(self._home / "auth_account"), "--app-account-file", str(self._home / "app_account")),
            *("--keys", str(self._mint.keys), "--table", str(self.table_file), "--token-review-url", self._reviewer.url),
            *("--token-review-ca", str(self._broker.pki.ca), "--token-review-token", str(self._reviewer.bearer_file)),
        ]
        started = []
        for n in range(self._count):
            with (self._home / f"signer-{n}.log").open("ab") as log:
                started.append(subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT))  # noqa: S603
        self._processes += started
        deadline = time.monotonic() + timeout
        while self._broker.log_text().count(_SIGNER_SUBSCRIBED) < before + self._count:
            if exited := [process for process in started if process.poll() is not None]:
                raise RuntimeError(f"a signer exited ({exited[0].returncode}) before it subscribed: {self.log_text()[-800:]}")
            if time.monotonic() > deadline:
                raise TimeoutError(f"the signers did not subscribe within {timeout} s: {self.log_text()[-800:]}")
            time.sleep(0.05)

    def stop(self) -> None:
        running, self._processes = [process for process in self._processes if process.poll() is None], []
        for process in running:
            process.terminate()
        for process in running:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def log_text(self) -> str:
        return "".join(path.read_text(errors="replace") for path in sorted(self._home.glob("signer-*.log")))

    def decisions(self) -> list[Decision]:
        """Every decision the signers logged, one signer after the other."""
        return [Decision.model_validate_json(line) for line in self.log_text().splitlines() if line.startswith('{"event":')]


class Pod(BaseModel):
    """All that a session user's pod is given for the bus: a directory with its token and the bus's CA."""

    model_config = ConfigDict(frozen=True)

    user: str
    home: Path

    @property
    def token_file(self) -> Path:
        return self.home / "token"

    @property
    def ca_file(self) -> Path:
        return self.home / "ca.crt"

    def env(self, url: str, session_seconds: int) -> dict[str, str]:
        """The environment variables the chart gives a pod for its bus connection."""
        return {
            "RASK_BUS_URL": url,
            "RASK_BUS_USER": self.user,
            "RASK_BUS_TOKEN_FILE": str(self.token_file),
            "RASK_BUS_CA_FILE": str(self.ca_file),
            "RASK_BUS_SESSION_SECONDS": str(session_seconds),
        }

    def settings(self, url: str, session_seconds: int) -> BusSettings:
        return BusSettings.model_validate(self.env(url, session_seconds))

    def presenting(self, session_seconds: int) -> dict[str, str]:
        """The part of `env` that maintenance's queue reads. It takes its bus from `MAINTENANCE_NATS_URL`."""
        return {name: value for name, value in self.env("", session_seconds).items() if name not in ("RASK_BUS_URL", "RASK_BUS_USER")}


class Rig:
    """The servers, the signers and the reviewer together, and the pods and clients that connect to them.

    `sessions` and `static` are extra users for the test itself. Watch and probe as one of those, so that the calls of the
    chart's own users are only their services' own.
    """

    def __init__(
        self,
        tools: Tools,
        docs: tuple[dict[str, Any], ...],
        home: Path,
        *,
        sessions: Mapping[str, Permissions] | None = None,
        static: Mapping[str, Permissions] | None = None,
        session_seconds: int,
    ) -> None:
        self.tools, self.docs, self.home = tools, docs, home
        self.rendered, self.rendered_static = bus_users(docs)
        rig_sessions = {
            user: SessionUser(service_account=service_account(user), publish=permissions.publish, subscribe=permissions.subscribe)
            for user, permissions in (sessions or {}).items()
        }
        self.table = self.rendered.model_copy(update={"session_seconds": session_seconds, "users": {**self.rendered.users, **rig_sessions}})
        self.static = {**self.rendered_static, **(static or {})}
        self.pki = Pki.make(home / "pki")
        self.mint = mint(tools.nsc, self.static, {user: row.permissions() for user, row in self.table.users.items()}, home / "nsc", home / "signer" / "keys")
        self.broker = Broker(tools.nats_server, self.mint, self.pki, home / "broker")
        self.reviewer = Reviewer(self.table.audience, home / "signer")
        self.signers = Signers(tools.signer, self.mint, self.broker, self.reviewer, self.table, home / "signer")
        self._pods = 0

    def start(self) -> None:
        """Start everything, or stop what did start if one part fails."""
        try:
            self.broker.start()
            self.reviewer.start()
            self.signers.start()
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        with contextlib.suppress(Exception):
            self.signers.stop()
        with contextlib.suppress(Exception):
            self.reviewer.stop()
        self.broker.stop()

    @property
    def url(self) -> str:
        return self.broker.url

    def pod(self, user: str, *, account: str | None = None) -> Pod:
        """A new pod of `user`, with a token issued to `account`, by default the user's own ServiceAccount."""
        self._pods += 1
        pod = Pod(user=user, home=self.home / "pods" / f"{user}-{self._pods}")
        pod.home.mkdir(parents=True)
        pod.token_file.write_text(self.reviewer.issue(account or self.table.users[user].service_account))
        shutil.copyfile(self.pki.ca, pod.ca_file)
        return pod

    def presenting(self, user: str) -> Presenting:
        """What a client connects with as `user`: a static user's creds, or a new token."""
        if user in self.mint.credentials:
            return self.mint.credentials[user]
        return Session(user=user, token=SecretStr(self.reviewer.issue(self.table.users[user].service_account)))

    def permissions(self, user: str) -> Permissions:
        return self.table.users[user].permissions() if user in self.table.users else self.static[user]

    async def client(self, user: str, *, name: str | None = None, inbox: str | None = None, answer_within: float = 3.0, url: str | None = None) -> Client:
        """Connect as `user`. `name` counts only for a static user, since the signer needs the user's own name."""
        presenting = self.presenting(user)
        named = user if isinstance(presenting, Session) else name or user
        return await Client.connect(url or self.url, presenting, named, inbox or self.permissions(user).inbox, answer_within, trust=self.pki.trust())

    @contextlib.contextmanager
    def sessions_of(self, seconds: int) -> Generator[None]:
        """Make new sessions last `seconds` while the block runs."""
        was = self.table
        self.signers.write(was.model_copy(update={"session_seconds": seconds}))
        try:
            yield
        finally:
            self.signers.write(was)

    async def scope(self, user: str, permissions: Permissions) -> list[str]:
        """Change what `user`'s sessions may do, and tell the servers. Returns a line per server that did not take it."""
        await asyncio.to_thread(self.mint.scope, user, self.permissions(user), permissions)
        self.table = self.table.model_copy(update={"users": {**self.table.users, user: self.table.users[user].model_copy(update=permissions.model_dump())}})
        return await self.broker.push(self.mint.app_account, await asyncio.to_thread(self.mint.app_jwt))

    async def withdraw(self, user: str) -> list[str]:
        """Remove `user`'s signing key, and tell the servers. Returns a line per server that did not take it."""
        await asyncio.to_thread(self.mint.withdraw, user)
        return await self.broker.push(self.mint.app_account, await asyncio.to_thread(self.mint.app_jwt))

    def run_cli(self, args: list[str], user: str, home: Path, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        """Run one nats CLI command as the static user `user`."""
        credential = self.mint.credentials[user]
        return subprocess.run(  # noqa: S603
            [str(self.tools.box_cli), "--server", self.url, "--tlsca", str(self.pki.ca), "--creds", str(credential.creds_file), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
            check=False,
        )

    def run_stream_job(self, script: str, home: Path, timeout: float = 90.0) -> subprocess.CompletedProcess[str]:
        """Run the stream Job's `script` as its pod would, with the chart's environment and a token but no creds file."""
        pod = self.pod("admin")
        return subprocess.run(  # noqa: S603
            ["/bin/sh", "-c", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**_stream_job_environment(self.docs, pod.token_file, pod.ca_file, home), "PATH": f"{self.tools.job_cli.parent}:/usr/bin:/bin"},
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def run_stream_job_until_done(self, script: str, home: Path, timeout: float) -> list[subprocess.CompletedProcess[str]]:
        """Run the stream Job's `script` until it succeeds or has run three times, waiting between runs as Kubernetes does.

        One failure is no error: on a loaded host, creating a stream with three copies can outlast the CLI's deadline.
        Returns every run in order.

        Raises:
            subprocess.TimeoutExpired: A run did not finish within `timeout` seconds.
        """
        runs: list[subprocess.CompletedProcess[str]] = []
        for wait in (0.0, *JOB_BACKOFF):
            time.sleep(wait)
            runs.append(self.run_stream_job(script, home, timeout))
            if runs[-1].returncode == 0:
                break
        return runs


class Link:
    """A relay between one client and the broker that can cut the connection, or lose or delay what the client sends.

    It ends TLS on both sides with the rig's own certificate, so that it can read the NATS protocol in between.
    """

    def __init__(self, target_port: int, pki: Pki) -> None:
        self._target_port = target_port
        self._pki = pki
        #: The port the relay listens on, the same one after a cut.
        self.port: int | None = None
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._dropped: set[str] = set()
        self._lag = 0.0

    @property
    def url(self) -> str:
        if self.port is None:
            raise RuntimeError("the link has not started, so it listens on no port yet")
        return f"tls://127.0.0.1:{self.port}"

    @property
    def down(self) -> bool:
        """Whether the relay takes no new connection and every relayed one has closed."""
        return self._server is None and not self._writers

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._relay, "127.0.0.1", self.port or 0, limit=_LINE_LIMIT)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def cut(self, down: float) -> None:
        """Drop every relayed connection and refuse new ones for `down` seconds."""
        await self.stop()
        await asyncio.sleep(down)
        await self.start()

    def drop(self, pattern: str) -> None:
        """Lose every publish the client sends on a subject that matches `pattern`, until `flow`."""
        self._dropped.add(pattern)

    def lag(self, seconds: float) -> None:
        """Deliver everything the client sends `seconds` late, until `flow`. What the broker sends is not delayed."""
        self._lag = seconds

    def flow(self) -> None:
        """End every `drop` and `lag`."""
        self._dropped.clear()
        self._lag = 0.0

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for writer in list(self._writers):
            writer.close()

    async def _relay(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        self._writers.add(client_writer)
        try:
            broker_reader, broker_writer = await asyncio.open_connection("127.0.0.1", self._target_port, limit=_LINE_LIMIT)
        except OSError:
            client_writer.close()
            self._writers.discard(client_writer)
            return
        self._writers.add(broker_writer)
        try:
            async with asyncio.timeout(_HANDSHAKE_SECONDS):
                await broker_writer.start_tls(self._pki.trust(), server_hostname="127.0.0.1")
                await client_writer.start_tls(self._pki.serving())
        except ConnectionError, OSError, ssl.SSLError, TimeoutError:
            for writer in (client_writer, broker_writer):
                writer.close()
                self._writers.discard(writer)
            return

        loop = asyncio.get_running_loop()
        # Each frame carries the time it was read, so that the delays of a lag do not add up.
        sent: asyncio.Queue[tuple[float, bytes]] = asyncio.Queue()

        async def read_client() -> None:
            try:
                while frame := await self._client_frame(client_reader):
                    sent.put_nowait((loop.time(), frame))
            except ConnectionError, OSError, ssl.SSLError, asyncio.IncompleteReadError:
                pass
            finally:
                sent.put_nowait((loop.time(), b""))

        async def to_broker() -> None:
            try:
                while (frame := await sent.get())[1]:
                    await asyncio.sleep(max(0.0, frame[0] + self._lag - loop.time()))
                    broker_writer.write(frame[1])
                    await broker_writer.drain()
            except ConnectionError, OSError, ssl.SSLError:
                pass
            finally:
                broker_writer.close()
                self._writers.discard(broker_writer)

        async def to_client() -> None:
            try:
                while chunk := await broker_reader.read(65536):
                    client_writer.write(chunk)
                    await client_writer.drain()
            except ConnectionError, OSError, ssl.SSLError:
                pass
            finally:
                client_writer.close()
                self._writers.discard(client_writer)

        await asyncio.gather(read_client(), to_broker(), to_client())

    async def _client_frame(self, reader: asyncio.StreamReader) -> bytes:
        """The client's next protocol line, with its payload if it is a publish; empty once the client has closed.

        A publish that `drop` matches is skipped.
        """
        while line := await reader.readline():
            words = line.split()
            if not words or words[0].upper() not in (b"PUB", b"HPUB"):
                return line
            payload = await reader.readexactly(int(words[-1]) + 2)
            if not any(matches(pattern, words[1].decode()) for pattern in self._dropped):
                return line + payload
        return b""


#: The longest protocol line the relay reads. A client's CONNECT holds its whole JWT.
_LINE_LIMIT = 1 << 20
#: How long both TLS handshakes may take together.
_HANDSHAKE_SECONDS = 10.0


def matches(pattern: str, subject: str) -> bool:
    """Whether `subject` matches the NATS subject `pattern`, where `*` is one token and a final `>` one or more.

    `subject` may be the pattern of a subscription, whose wildcards then count as ordinary tokens.
    """
    wanted, tokens = pattern.split("."), subject.split(".")
    for index, token in enumerate(wanted):
        if token == ">":
            return len(tokens) > index
        if index >= len(tokens) or token not in ("*", tokens[index]):
            return False
    return len(tokens) == len(wanted)


class Violation(BaseModel):
    """One publish or subscription the broker refused. `Mint.user_of` turns `user_key` into the user."""

    model_config = ConfigDict(frozen=True)

    user_key: str
    connection: str
    kind: str
    subject: str


def violations(log: str) -> list[Violation]:
    return [Violation(connection=m[2] or f"cid:{m[1]}", user_key=m[3] or f"user:{m[4]}", kind=m[5], subject=m[6]) for m in _VIOLATION.finditer(log)]


class Call(BaseModel):
    """One publish or subscription a client sent."""

    model_config = ConfigDict(frozen=True)

    kind: str
    subject: str


def client_calls(log: str) -> dict[str, set[Call]]:
    """Every publish and subscription each user sent, keyed by what the log calls the user (`Mint.who`)."""
    seen: dict[str, set[Call]] = {}
    for m in _CLIENT_OP.finditer(log):
        seen.setdefault(m[3] or f"user:{m[4]}", set()).add(Call(kind="subscribe" if m[5] == "SUB" else "publish", subject=m[6]))
    return seen


def unused_grants(permissions: Permissions, calls: set[Call]) -> list[str]:
    """Each grant in `permissions` that none of `calls` needed."""
    unused = [f"publish {grant}" for grant in permissions.publish if not any(c.kind == "publish" and matches(grant, c.subject) for c in calls)]
    return unused + [f"subscribe {grant}" for grant in permissions.subscribe if not any(c.kind == "subscribe" and matches(grant, c.subject) for c in calls)]


async def ignore_refusal(_: Exception) -> None:
    """nats-py's `error_cb`. Refusals are read from the broker's log instead."""


class Client:
    """A nats-py connection authenticated as one user."""

    def __init__(self, nc: NatsClient, answer_within: float) -> None:
        self.nc = nc
        self.js = nc.jetstream()
        self._answer_within = answer_within

    @classmethod
    async def connect(cls, url: str, presenting: Presenting, name: str, inbox: str = "_INBOX", answer_within: float = 3.0, *, trust: ssl.SSLContext) -> Self:
        """Connect as the user of `presenting`.

        Args:
            inbox: The prefix replies arrive under, which the user must be allowed to subscribe to.
            answer_within: How many seconds each request waits. A refused request is never answered, so keep it short where
                refusals are expected. Where every request is allowed, 3 seconds can be too short on a busy host.
        """
        nc = await nats.connect(
            url,
            **{"name": name, **presenting.options()},
            error_cb=ignore_refusal,
            allow_reconnect=False,
            max_reconnect_attempts=0,
            connect_timeout=5,
            inbox_prefix=inbox,
            tls=trust,
        )
        return cls(nc, answer_within)

    async def settle(self) -> None:
        """Return once the server has processed everything this client sent.

        One flush is not enough: nats-py 2.17.0 sends its PING ahead of publishes that are still in its buffer.
        """
        await self.nc.flush()
        await self.nc.flush()

    async def request(self, subject: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """The answer to a JetStream API request; `None` when none came, as when the request is refused."""
        try:
            reply = await self.nc.request(subject, json.dumps(body or {}).encode(), timeout=self._answer_within)
        except TimeoutError, NoRespondersError:
            return None
        return json.loads(reply.data)

    async def publish(self, subject: str, payload: bytes, *, timeout: float, headers: dict[str, str] | None = None) -> PubAck:
        """Publish to a stream, as `bus.publish_stored` does."""
        return await publish_stored(self.js, subject, payload, timeout=timeout, headers=headers)

    async def close(self) -> None:
        await self.nc.close()


def stream_job_script(docs: tuple[dict[str, Any], ...], url: str, *, retire: bool = False) -> str:
    """The rendered script of the Job that declares the chart's streams, with `url` as its bus.

    With `retire`, the script of the Job that afterwards removes what the chart no longer declares.

    Raises:
        LookupError: The chart rendered no such Job, or its script names no bus.
    """
    phase = re.compile(r"-nats-stream-retire-r\d+$" if retire else r"-nats-stream-r\d+$")
    jobs = [d for d in docs if d.get("kind") == "Job" and phase.search(d["metadata"]["name"])]
    if len(jobs) != 1:
        raise LookupError(f"the render holds {len(jobs)} Jobs named *{phase.pattern}")
    script = jobs[0]["spec"]["template"]["spec"]["containers"][0]["command"][2]
    rendered = _JOB_BUS.search(script)
    if rendered is None:
        raise LookupError(f"the {jobs[0]['metadata']['name']} script names no bus")
    return script.replace(rendered.group(1), url)


#: The seed of a user, account or operator key.
SEED: Final = re.compile(r"\bS[UAO][A-Z2-7]{56}\b")


def nats_user_jwts(text: str) -> list[str]:
    """The subject of each NATS user JWT in `text`."""
    found = []
    for candidate in _JWT.findall(text):
        payload = candidate.split(".")[1]
        try:
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except ValueError:
            continue
        if isinstance(claims, dict) and (claims.get("nats") or {}).get("type") == "user":
            found.append(str(claims.get("sub")))
    return found


def secrets_in(paths: list[Path], environments: Mapping[str, Mapping[str, str]], tokens: list[str]) -> list[str]:
    """A line for each seed or user JWT in the files under `paths` or in the environments of processes.

    A token counts only in an environment, since a pod's own token file must hold one.
    """
    findings = []
    for root in paths:
        for path in [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file()):
            text = path.read_text(errors="replace")
            if SEED.search(text):
                findings.append(f"{path} holds an NKEY seed")
            findings += [f"{path} holds the NATS user JWT of {subject}" for subject in nats_user_jwts(text)]
    for process, environment in environments.items():
        for name, value in environment.items():
            if SEED.search(value):
                findings.append(f"{process}'s environment holds an NKEY seed in {name}")
            findings += [f"{process}'s environment holds the NATS user JWT of {subject} in {name}" for subject in nats_user_jwts(value)]
            if any(token in value for token in tokens):
                findings.append(f"{process}'s environment holds a bus token in {name}")
    return findings
