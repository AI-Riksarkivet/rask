"""The catalog's own `Settings` with test values.

A field not passed by name is still read from the environment, so pass every field the test depends on.
"""

from typing import Any, Final

from catalog.core.config import Settings


__all__ = ["DATABASE", "catalog_settings", "governed_settings"]

#: Required by the class; no door reads it, since an app's database is the one its lifespan opened.
DATABASE: Final[frozendict[str, Any]] = frozendict(
    {"database_host": "unused", "database_name": "unused", "database_credentials_dir": "unused", "database_role": "rask_catalog"}
)

#: Required by the class; the local-directory backend ignores the key pair.
_STORE_KEYS: Final[frozendict[str, Any]] = frozendict({"s3_access_key_id": "k", "s3_secret_access_key": "s", **DATABASE})

#: The class refuses FGA on without OIDC and an issuer whose people it can name.
_GOVERNED: Final[frozendict[str, Any]] = frozendict(
    {
        "oidc_enabled": True,
        "oidc_issuer": "https://idp.example",
        "oidc_audience": "lance",
        "oidc_idp_id": "dex",
        "oidc_connectors": {"local": "dex"},
        "fga_enabled": True,
        "fga_api_url": "http://openfga:8080",
    }
)


def catalog_settings(**fields: Any) -> Settings:  # noqa: ANN401 — any field of Settings, validated by it
    """The catalog's settings with authorization off and `fields` on top."""
    return Settings.model_validate({**_STORE_KEYS, **fields})


def governed_settings(**fields: Any) -> Settings:  # noqa: ANN401 — any field of Settings, validated by it
    """The catalog's settings with OIDC and FGA on and `fields` on top."""
    return Settings.model_validate({**_STORE_KEYS, **_GOVERNED, **fields})
