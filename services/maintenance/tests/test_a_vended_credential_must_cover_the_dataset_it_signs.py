"""The catalog answers a request for a write credential with the location of the table it is for.

A pass stops when the dataset it works on does not lie at or beneath that location.
"""

from collections.abc import Iterator

import httpx
import pytest
import respx
from pydantic import SecretStr
from tests.vend_answers import vended

from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceSettings
from maintenance.services import credentials


pytestmark = pytest.mark.usefixtures("catalog_identity_token")

CATALOG = "http://catalog:2333"
SCOPED = StorageOptions(key_pair=S3KeyPair(access_key_id="SCOPED", secret_access_key=SecretStr("scoped-secret")))
#: The catalog's key pair with maintenance's own store timeouts, since the catalog's answer names none.
SIGNED = SCOPED.with_options({"connect_timeout": "2000ms", "timeout": "30000ms", "client_max_retries": "0", "client_retry_timeout": "30"})


def _settings() -> MaintenanceSettings:
    return MaintenanceSettings(MAINTENANCE_S3_BUCKET="lance-catalog", MAINTENANCE_CATALOG_URL=CATALOG)


@pytest.fixture
def door() -> Iterator[respx.MockRouter]:
    """The catalog over HTTP. A request that no route matches fails the test."""
    with respx.mock() as router:
        yield router


def _vends(door: respx.MockRouter, table_id: str, location: str | None) -> None:
    """The catalog answers `table_id` with a key pair for `location`."""
    flat = {"aws_access_key_id": "SCOPED", "aws_secret_access_key": "scoped-secret"}
    answer = vended(flat, location=location)
    door.post(f"{CATALOG}/management/v1/table/{table_id}/credentials", params={"tier": "maintain"}).mock(return_value=httpx.Response(200, json=answer))


@pytest.mark.parametrize(
    ("answered", "held"),
    [
        pytest.param("s3://tracka-wh/425bbde2_tracka$rd2_28877454", "s3://tracka-wh/425bbde2_tracka$rd2_28877454/tree/dev", id="a-branch-under-the-root"),
        # The catalog percent-encodes the name in its answer, and the store keeps the directory under the plain name.
        pytest.param(
            "s3://tracka-wh/425bbde2_tracka$r%C3%A4ksm%C3%B6rg%C3%A5s", "s3://tracka-wh/425bbde2_tracka$räksmörgås", id="the-root-as-the-catalog-spells-it"
        ),
    ],
)
def test_a_dataset_under_the_table_root_is_covered(door: respx.MockRouter, answered: str, held: str) -> None:
    _vends(door, "tracka$rd2_28877454", answered)

    options = credentials.PassVends().write_options_for(held, _settings(), table_id="tracka$rd2_28877454")

    assert options == SIGNED, f"{held} was refused a credential vended for its own table root {answered}"


def test_a_dataset_whose_path_only_begins_with_the_table_root_is_refused(door: respx.MockRouter) -> None:
    """`...events2` is another table's directory, though its name begins with `...events`."""
    _vends(door, "bronze$events", "s3://lance-catalog/bronze/events")

    with pytest.raises(credentials.GovernedElsewhere):
        credentials.PassVends().write_options_for("s3://lance-catalog/bronze/events2", _settings(), table_id="bronze$events")
