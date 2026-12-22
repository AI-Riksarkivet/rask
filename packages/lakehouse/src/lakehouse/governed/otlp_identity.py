"""The identity a lakehouse service presents on every OTLP export: its pod's projected ServiceAccount token.

The OpenTelemetry SDK loads `session` from the entry point `rask_service_account`, which
`OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER` names. An export whose token cannot be read is not sent.
"""

from typing import override

import requests
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from requests.auth import AuthBase

from lakehouse.governed.machine_identity import identity_bearer


class OtlpIdentitySettings(BaseSettings):
    """Where this pod's projected token for the OTLP gateway's audience is."""

    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    #: Empty when none is configured, and then `session` refuses.
    token_file: str = Field(default="", alias="RASK_OTLP_TOKEN_FILE")


class _ProjectedToken(AuthBase):
    """Presents the token its file holds as each request is sent."""

    def __init__(self, path: str) -> None:
        self._path = path

    @override
    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers.update(identity_bearer(self._path))
        return r


def session() -> requests.Session:
    """The session every OTLP/HTTP exporter of this process sends with, presenting the pod's token on each request.

    Raises:
        RuntimeError: No token file is configured.
    """
    path = OtlpIdentitySettings().token_file
    if not path:
        raise RuntimeError("RASK_OTLP_TOKEN_FILE names no token file, so an export could not say who sent it")
    sender = requests.Session()
    sender.auth = _ProjectedToken(path)
    return sender


__all__ = [
    "OtlpIdentitySettings",
    "session",
]
