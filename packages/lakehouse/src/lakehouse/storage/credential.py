"""An object-store credential as one value, and the error of a service that holds none."""

from lance_namespace import ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, SecretStr


class S3KeyPair(BaseModel):
    """An object-store access key: its id, its secret, and the session token a temporary one carries.

    The store refuses a temporary key without its token. The secret and the token are `SecretStr`, so no repr or log line
    shows them.
    """

    model_config = ConfigDict(frozen=True)

    access_key_id: str
    secret_access_key: SecretStr
    session_token: SecretStr | None = None


class StoreCredentialUnavailableError(ServiceUnavailableError):
    """Raised when a service holds no unexpired store credential, so nothing is signed; answered 503."""


__all__ = [
    "S3KeyPair",
    "StoreCredentialUnavailableError",
]
