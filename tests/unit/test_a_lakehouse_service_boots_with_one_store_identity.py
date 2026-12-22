"""A service signs in to the object store with its ServiceAccount token, and refuses to start with a second identity."""

from collections.abc import Mapping

import pytest

from catalog.core.config import Settings
from lakehouse.storage.credential import StoreCredentialUnavailableError
from maintenance.core.config import MaintenanceSettings
from tests.catalog_settings import DATABASE


@pytest.mark.usefixtures("secret_store")
@pytest.mark.parametrize(
    ("settings", "required"),
    [
        pytest.param(Settings, DATABASE, id="catalog"),
        pytest.param(MaintenanceSettings, {}, id="maintenance"),
    ],
)
def test_a_service_the_chart_named_a_secret_store_is_handed_no_key_pair(
    settings: type[Settings] | type[MaintenanceSettings], required: Mapping[str, object]
) -> None:
    """A key pair left in its environment signs nothing, even with the setting that would allow one."""
    built = settings.model_validate({**required, "s3_access_key_id": "x", "s3_secret_access_key": "x"})

    with pytest.raises(StoreCredentialUnavailableError, match="signs with its ServiceAccount token alone"):
        built.s3_key_pair()


@pytest.mark.parametrize(
    ("given", "refusal"),
    [
        pytest.param({"vending_mode": "web_identity"}, "LANCE_S3_WEB_IDENTITY_TOKEN_FILE", id="a-vend-with-no-token-to-exchange"),
        pytest.param({"s3_web_identity_token_file": "/t"}, "LANCE_S3_STS_ENDPOINT", id="a-token-sent-to-the-public-aws-sts"),
        pytest.param(
            {"s3_web_identity_token_file": "/t", "s3_sts_endpoint": "http://sts:9000", "s3_access_key_id": "x", "s3_secret_access_key": "x"},
            "second identity",
            id="a-key-pair-beside-the-token",
        ),
        pytest.param(
            {
                "vending_mode": "web_identity",
                "s3_web_identity_token_file": "/t",
                "s3_sts_endpoint": "http://sts:9000",
                "s3_server_side_encryption": "aws:kms",
                "s3_sse_kms_key_id": "1234abcd-12ab-34cd-56ef-1234567890ab",
            },
            "key ARN",
            id="a-kms-key-no-vended-session-can-be-granted",
        ),
        pytest.param({"vending_ttl_seconds": 899}, "greater than or equal to 900", id="a-vend-shorter-than-sts-issues"),
        pytest.param({"vending_ttl_seconds": 43201}, "less than or equal to 43200", id="a-vend-longer-than-sts-issues"),
    ],
)
def test_the_catalogs_store_identity_fails_closed_at_boot(given: dict[str, object], refusal: str) -> None:
    """Each setting is refused at start, because it would fail or leak later.

    Without an STS endpoint boto3 sends the token to the public one of AWS. A session policy grants a KMS key only by its
    ARN. STS refuses a credential whose lifetime is out of its bounds.
    """
    with pytest.raises(ValueError, match=refusal):
        Settings.model_validate({**DATABASE, **given})
