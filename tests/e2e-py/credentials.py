"""The credentials a live run hands the suites, each read from a file of its own.

The runner (`scripts/e2e_live.sh`, `scripts/e2e_stack.sh`) writes them to a directory only its user can read and exports
that directory's name. A secret in the environment would reach every process the run starts.
"""

import os
from enum import StrEnum
from pathlib import Path


#: The environment variable that names the directory a runner writes the credentials to.
_DIRECTORY_VARIABLE = "LANCE_E2E_CREDENTIALS"


class Credential(StrEnum):
    """A credential a runner may write, by the name of its file."""

    #: A token of the suites' own store identity, which the store's STS exchanges for a session (`store_identity`).
    STORE_TOKEN = "store-token"
    #: A bearer of the estate's admin.
    TOKEN = "token"
    #: The secret of the sign-in client the password grant presents.
    DEX_SECRET = "dex-secret"
    #: The OpenFGA model hook's ServiceAccount token. It expires during a run, so read the file again for each use.
    FGA_TOKEN = "fga-token"
    #: The console's ServiceAccount token for the catalog's audience. That account is granted nothing.
    SERVICE_TOKEN = "service-token"


def credential_path(name: Credential) -> str | None:
    """The file holding the credential, or None when the run supplied none."""
    directory = os.environ.get(_DIRECTORY_VARIABLE)
    if not directory:
        return None
    path = Path(directory) / name
    return str(path) if path.is_file() else None


def credential(name: Credential, default: str = "") -> str:
    """The credential the run supplied, or `default` when it supplied none."""
    path = credential_path(name)
    return Path(path).read_text(encoding="utf-8").strip() if path else default
