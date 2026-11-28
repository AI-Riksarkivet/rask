"""A lakehouse service's fail-closed store identity ([[XC-083]], [[XC-084]], ADR 0170): a service that would hold a second
identity, or hand its token to the wrong STS, refuses to boot, and one the chart named a secret store is handed no key
pair to sign with."""

from collections.abc import Mapping

import pytest

from catalog.core.config import Settings
from lakehouse.storage.credential import StoreCredentialUnavailableError
from lineage.core.config import LineageSettings
from maintenance.core.config import MaintenanceSettings
from tests.catalog_settings import DATABASE


@pytest.mark.usefixtures("secret_store")
@pytest.mark.parametrize(
    ("settings", "required"),
    [
        pytest.param(Settings, DATABASE, id="catalog"),
        pytest.param(LineageSettings, {}, id="lineage"),
        pytest.param(MaintenanceSettings, {}, id="maintenance"),
    ],
)
def test_a_service_the_chart_named_a_secret_store_is_handed_no_key_pair(
    settings: type[Settings] | type[LineageSettings] | type[MaintenanceSettings], required: Mapping[str, object]
) -> None:
    """On the estate every service has a secret store, and its store identity is then its ServiceAccount token: a key
    pair in its environment signs nothing, whatever acknowledgement stands beside it."""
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
    ],
)
def test_the_catalogs_store_identity_fails_closed_at_boot(given: dict[str, object], refusal: str) -> None:
    """A catalog boots with exactly one store identity, and on the estate that is its ServiceAccount token (ADR 0170).

    Without an STS endpoint boto3 resolves the PUBLIC AWS STS endpoint and would POST the token there, and a pair beside
    the token is a second identity. A vend encrypting with KMS names its key by ARN, since a session policy grants a key
    only by its ARN ([[LH-262]]).
    """
    with pytest.raises(ValueError, match=refusal):
        Settings.model_validate({**DATABASE, **given})
