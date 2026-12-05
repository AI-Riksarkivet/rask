"""A database credential as the secret store's database engine issues one, issued here with the chart's own statements.

The engine fills the statements of `chart/files/database-credential.json` as text (`{{name}}`, `{{password}}`,
`{{expiration}}`) and runs each set in one transaction as its issuer; the chart fills `{{base}}` with the base role the
credential acts as. This helper does the same, logged in as the issuer `provision.sql` makes, so a test's credential is
made and ended exactly as the store makes and ends the catalog's: a login role in its base role, valid until its lease
ends, whose sessions the revocation ends before it drops the role. A revocation the server refuses changes nothing, as
on the estate, where the role and its sessions then outlive the lease. A credential reaches the process as the files the
kubelet writes from the Secret the chart's ExternalSecret makes, `username`, `password` and the time it was issued
(`lakehouse.database.CREDENTIAL_ISSUED_FILE`), laid out as the kubelet lays them out.
"""

import json
import pathlib
import secrets
import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Final, LiteralString, Protocol, cast

import psycopg
from pydantic import BaseModel, ConfigDict, Field

from lakehouse.database import CREDENTIAL_ISSUED_FILE


#: The chart's issuance statements, the one definition the chart, the Dagger lane and these tests read.
STATEMENTS: Final = pathlib.Path(__file__).resolve().parents[1] / "chart" / "files" / "database-credential.json"

#: The kubelet's name for the link to a mounted Secret's current version (`pkg/volume/util/atomic_writer.go`).
_CURRENT_VERSION: Final = "..data"


class IssuedCredential(BaseModel):
    """One credential the engine issued: its login role, its password, the base role it acts in, when it was issued and
    when it expires."""

    model_config = ConfigDict(frozen=True)

    username: str
    password: str
    base: str
    valid_until: datetime
    issued_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CredentialIssuer(Protocol):
    """Issues a credential in ``base`` that lives ``lifetime`` (an hour unless given)."""

    def __call__(self, base: str, *, lifetime: timedelta = ...) -> IssuedCredential: ...


def _filled(statement: str, credential: IssuedCredential) -> LiteralString:
    filled = (
        statement.replace("{{name}}", credential.username)
        .replace("{{password}}", credential.password)
        .replace("{{expiration}}", credential.valid_until.strftime("%Y-%m-%d %H:%M:%S%z"))
        .replace("{{base}}", credential.base)
    )
    # The statement is the chart's, from git, and every value is one this module minted: a hex token, a role name the
    # suite's roles fix, a timestamp. The engine fills the same text the same way.
    return cast("LiteralString", filled)


def _run(conninfo: str, kind: str, credential: IssuedCredential, *, before_commit: Callable[[], None] | None = None) -> None:
    """Run the ``kind`` statements for ``credential`` in one transaction, which a refused statement rolls back whole;
    ``before_commit`` runs once every statement has, before the transaction commits."""
    statements = json.loads(STATEMENTS.read_text(encoding="utf-8"))[kind]
    with psycopg.connect(conninfo) as connection:
        for statement in statements:
            connection.execute(_filled(statement, credential))
        if before_commit is not None:
            before_commit()


def issue(conninfo: str, *, base: str, lifetime: timedelta = timedelta(hours=1)) -> IssuedCredential:
    """Issue a credential in ``base``, logged in as the issuer ``conninfo`` names, valid for ``lifetime``."""
    issued_at = datetime.now(UTC)
    credential = IssuedCredential(
        username=f"v-test-{base}-{secrets.token_hex(6)}", password=secrets.token_hex(16), base=base, valid_until=issued_at + lifetime, issued_at=issued_at
    )
    _run(conninfo, "creation_statements", credential)
    return credential


def revoke(conninfo: str, credential: IssuedCredential, *, before_commit: Callable[[], None] | None = None) -> bool:
    """End ``credential``'s lease as the engine does, logged in as the issuer ``conninfo`` names, with ``before_commit``
    run inside its transaction once its statements have: its role is dropped and its sessions are ended. False when the
    server refuses it, which leaves both as they were: the role still owns something its drop would orphan, or the issuer
    may not end the sessions."""
    try:
        _run(conninfo, "revocation_statements", credential, before_commit=before_commit)
    except psycopg.errors.InsufficientPrivilege, psycopg.errors.DependentObjectsStillExist:
        return False
    return True


def render(directory: pathlib.Path, credential: IssuedCredential) -> None:
    """Write ``credential`` into ``directory`` as the kubelet writes a mounted Secret's new version: its files in a
    directory of their own (its issue time in Unix seconds, as ESO's ``unixEpoch`` writes it), the link to the current
    version swapped to it with one rename, each file a link through that, and the old version removed. The directory is
    made where it is not there yet, as a mount's directory always is."""
    directory.mkdir(parents=True, exist_ok=True)
    current = directory / _CURRENT_VERSION
    previous = current.resolve() if current.is_symlink() else None
    version = directory / f"..{time.time_ns()}"
    version.mkdir()
    files = {"username": credential.username, "password": credential.password, CREDENTIAL_ISSUED_FILE: str(int(credential.issued_at.timestamp()))}
    for name, text in files.items():
        (version / name).write_text(text, encoding="utf-8")
    staged = directory / f"{_CURRENT_VERSION}_tmp"
    staged.symlink_to(version.name)
    staged.rename(current)
    for name in files:
        if not (directory / name).is_symlink():
            (directory / name).symlink_to(f"{_CURRENT_VERSION}/{name}")
    if previous is not None:
        shutil.rmtree(previous)


def sessions_of(conninfo: str, username: str) -> int:
    """How many sessions the server holds open for ``username`` now."""
    with psycopg.connect(conninfo, autocommit=True) as connection:
        row = connection.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (username,)).fetchone()
    return int(row[0]) if row is not None else 0


def role_exists(conninfo: str, username: str) -> bool:
    """Whether the server still holds the login role ``username``."""
    with psycopg.connect(conninfo, autocommit=True) as connection:
        return connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (username,)).fetchone() is not None
