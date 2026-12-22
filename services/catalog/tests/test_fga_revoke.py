"""The revoke of a dropped object's grants, on the answers a real OpenFGA does not give on demand."""

import asyncio
import logging
from typing import Any, cast

import pytest
from lance_namespace import ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientTuple
from openfga_sdk.exceptions import ApiException
from openfga_sdk.models import ReadResponse

from catalog.api.authz import object_grants
from catalog.api.authz.context import AuthzContext
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.governed.audit import AUDIT_LOGGER
from tests.catalog_settings import governed_settings
from tests.fga_answers import answer, tuple_json


def _client(c: object) -> OpenFgaClient:
    """A fake as the SDK's client type. It has only the methods called."""
    return cast(OpenFgaClient, c)


def _keys(tuples: list[ClientTuple]) -> set[tuple[str, str, str]]:
    return {(t.user, t.relation, t.object) for t in tuples}


class _PartialMissingClient:
    """Answers three tuples, and refuses the middle one's delete as already gone.

    OpenFGA's Write is one transaction, so a single delete of all three would leave all three in place.
    """

    def __init__(self) -> None:
        self.deleted: list[ClientTuple] = []

    async def read(self, *_a: object, **_k: object) -> ReadResponse:
        return answer(
            {
                "tuples": [
                    tuple_json("user:a", "owner", "table:t"),
                    tuple_json("user:b", "reader", "table:t"),
                    tuple_json("user:c", "writer", "table:t"),
                ],
                "continuation_token": "",
            },
            ReadResponse,
        )

    async def write(self, body: Any, *_a: object, **_k: object) -> None:
        t = body.deletes[0]
        if t.relation == "reader":
            raise _absent_delete_400()
        self.deleted.append(t)


#: The object a dropped table's grants are held by.
_TABLE = fga_ids.table_object("0b6f8a52-4c1e-4f7a-9d3e-2a1c5b7e9f01")


def test_a_revoke_with_authorization_on_and_no_client_fails_closed() -> None:
    """Read as "authorization is off", a missing client would let the dropped object keep its grants in silence."""
    with pytest.raises(ServiceUnavailableError, match="authorization service is not available"):
        asyncio.run(object_grants.revoke_ownership(AuthzContext(client=None, settings=governed_settings(), token=None), obj=_TABLE, origin="lifecycle_delete"))


def _absent_delete_400() -> ApiException:
    """The exception the SDK raises for a delete of an absent tuple.

    The SDK parses the body into `parsed_exception`, where `.code` comes from. A bare `ApiException` has no code.
    """
    from openfga_sdk.models.error_code import ErrorCode
    from openfga_sdk.models.validation_error_message_response import ValidationErrorMessageResponse

    exc = ApiException(status=400, reason="Bad Request")
    exc.parsed_exception = ValidationErrorMessageResponse(
        code=ErrorCode.WRITE_FAILED_DUE_TO_INVALID_INPUT,
        message="cannot delete a tuple which does not exist: ... tuple to be deleted did not exist",
    )
    return exc


def test_a_tuple_already_gone_blocks_no_other_revoke_and_is_audited_as_absent(caplog: pytest.LogCaptureFixture) -> None:
    """OpenFGA does not check a delete against the model, so a misspelled relation answers as a tuple already gone.

    Audited as a revoke, it would leave the real grant standing while the trail said it was gone.
    """
    fake = _PartialMissingClient()

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        removed = asyncio.run(fga_writes.revoke_object_tuples(_client(fake), "table:t", actor="test", origin="create"))

    gone = {("user:a", "owner", "table:t"), ("user:c", "writer", "table:t")}
    assert (_keys(fake.deleted), _keys(removed)) == (gone, gone)
    audited = {(r.__dict__["audit.grantee"], r.__dict__["audit.relation"], r.__dict__.get("audit.reason")) for r in caplog.records if r.name == AUDIT_LOGGER}
    assert audited == {("user:a", "owner", None), ("user:c", "writer", None), ("user:b", "reader", "tuple_absent")}


class _WriteRefusedClient:
    """One Write, answered with `exc`."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def write(self, *_a: object, **_k: object) -> None:
        raise self.exc


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(ApiException(status=409, reason="Conflict"), id="a-sql-datastore-rolled-back-the-loser"),
        pytest.param(ApiException(status=503, reason="Service Unavailable"), id="an-outage"),
    ],
)
def test_commit_unless_changed_reports_a_rolled_back_write_and_fails_closed_on_an_outage(exc: ApiException) -> None:
    """A 409 is a Write a SQL datastore rolled back for an overlapping one: nothing committed, so the caller reads again.

    After an outage the outcome is unknown. OpenFGA's memory datastore never answers 409, so a fake does here.
    """
    tup = ClientTuple(user="revision:2", relation="admin_revision", object="project:acme")

    async def commit() -> bool:
        return await fga_writes.commit_unless_changed(_client(_WriteRefusedClient(exc)), deletes=[], writes=[tup], actor="a", origin="grant_api")  # noqa: TID251

    if exc.status == 409:
        assert asyncio.run(commit()) is False
    else:
        with pytest.raises(ServiceUnavailableError):
            asyncio.run(commit())
