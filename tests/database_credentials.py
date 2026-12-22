"""Database credentials issued and revoked as the secret store's database engine does it.

It runs the chart's own statements, each set in one transaction, logged in as the issuer `provision.sql` makes. A
credential is a login role in its base role, valid until its lease ends.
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


#: The chart's issuance and revocation statements.
STATEMENTS: Final = pathlib.Path(__file__).resolve().parents[1] / "chart" / "files" / "database-credential.json"

#: The kubelet's name for the link to a mounted Secret's current version (`pkg/volume/util/atomic_writer.go`).
_CURRENT_VERSION: Final = "..data"


class IssuedCredential(BaseModel):
    """One issued credential: the login role `username`, acting in the base role `base`."""

    model_config = ConfigDict(frozen=True)

    username: str
    password: str
    base: str
    valid_until: datetime
    issued_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CredentialIssuer(Protocol):
    """Issues a credential in `base` that lives `lifetime` (an hour unless given)."""

    def __call__(self, base: str, *, lifetime: timedelta = ...) -> IssuedCredential: ...


def _filled(statement: str, credential: IssuedCredential) -> LiteralString:
    filled = (
        statement.replace("{{name}}", credential.username)
        .replace("{{password}}", credential.password)
        .replace("{{expiration}}", credential.valid_until.strftime("%Y-%m-%d %H:%M:%S%z"))
        .replace("{{base}}", credential.base)
    )
    # The engine fills the statements as text too; the statement is from git and every value is minted in this module.
    return cast("LiteralString", filled)


def _run(conninfo: str, kind: str, credential: IssuedCredential, *, before_commit: Callable[[], None] | None = None) -> None:
    """Run the `kind` statements in one transaction, calling `before_commit` after the last of them."""
    statements = json.loads(STATEMENTS.read_text(encoding="utf-8"))[kind]
    with psycopg.connect(conninfo) as connection:
        for statement in statements:
            connection.execute(_filled(statement, credential))
        if before_commit is not None:
            before_commit()


def issue(conninfo: str, *, base: str, lifetime: timedelta = timedelta(hours=1)) -> IssuedCredential:
    """Issue a credential in `base`; `conninfo` logs in as the issuer."""
    issued_at = datetime.now(UTC)
    credential = IssuedCredential(
        username=f"v-test-{base}-{secrets.token_hex(6)}", password=secrets.token_hex(16), base=base, valid_until=issued_at + lifetime, issued_at=issued_at
    )
    _run(conninfo, "creation_statements", credential)
    return credential


def revoke(conninfo: str, credential: IssuedCredential, *, before_commit: Callable[[], None] | None = None) -> bool:
    """End `credential`'s lease: its sessions are ended and its role is dropped.

    Returns:
        False when the server refused, because the role still owns something or the issuer may not end the sessions. The
        role and its sessions are then left as they were.
    """
    try:
        _run(conninfo, "revocation_statements", credential, before_commit=before_commit)
    except psycopg.errors.InsufficientPrivilege, psycopg.errors.DependentObjectsStillExist:
        return False
    return True


def render(directory: pathlib.Path, credential: IssuedCredential) -> None:
    """Write `credential` into `directory` as the kubelet writes a new version of a mounted Secret.

    The files go to a directory of their own and the `..data` link is swapped to it with one rename, so a reader sees the
    old version or the new one, never a mix. The issue time is in Unix seconds.
    """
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
    """How many sessions the server holds open for `username` now."""
    with psycopg.connect(conninfo, autocommit=True) as connection:
        row = connection.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (username,)).fetchone()
    return int(row[0]) if row is not None else 0


def role_exists(conninfo: str, username: str) -> bool:
    """Whether the server still holds the login role `username`."""
    with psycopg.connect(conninfo, autocommit=True) as connection:
        return connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (username,)).fetchone() is not None
