"""In-memory stand-ins for an OpenFGA store. They evaluate no model, so a claim about who may act, or which tuples a door
leaves, needs the real one (`openfga_store`)."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from openfga_sdk.client.models import ClientBatchCheckRequest, ClientBatchCheckResponse, ClientCheckRequest, ClientTuple, ClientWriteRequest
from openfga_sdk.client.models.batch_check_single_response import ClientBatchCheckSingleResponse
from openfga_sdk.client.models.list_objects_request import ClientListObjectsRequest
from openfga_sdk.client.models.list_users_request import ClientListUsersRequest
from openfga_sdk.exceptions import ApiException
from openfga_sdk.models import CheckResponse, ListObjectsResponse, ListUsersResponse, ReadRequestTupleKey, ReadResponse, Tuple, TupleKey
from openfga_sdk.models.error_code import ErrorCode
from openfga_sdk.models.validation_error_message_response import ValidationErrorMessageResponse

from lakehouse.governed.fga_ids import user_object
from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.governed.oidc import IDToken
from lakehouse.governed.principal import Principal, is_principal
from tests.app_state import app_of


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

type Triple = tuple[str, str, str]
type Options = dict[str, int | str | dict[str, int | str]] | None


class Grants:
    """A store that allows exactly the checks in `allowed`."""

    def __init__(self) -> None:
        self.allowed: set[Triple] = set()

    async def check(self, body: ClientCheckRequest, options: Options = None) -> CheckResponse:
        del options
        return CheckResponse(allowed=(body.user, body.relation, body.object) in self.allowed)

    async def batch_check(self, body: ClientBatchCheckRequest, options: Options = None) -> ClientBatchCheckResponse:
        del options
        return ClientBatchCheckResponse(
            result=[
                ClientBatchCheckSingleResponse(
                    allowed=(item.user, item.relation, item.object) in self.allowed,
                    request=ClientTuple(user=item.user, relation=item.relation, object=item.object),
                    correlation_id=item.correlation_id or "",
                )
                for item in body.checks
            ]
        )

    async def list_objects(self, body: ClientListObjectsRequest, options: Options = None) -> ListObjectsResponse:
        del options
        held = sorted(obj for user, relation, obj in self.allowed if (user, relation) == (body.user, body.relation))
        return ListObjectsResponse(objects=[obj for obj in held if obj.startswith(f"{body.type}:")])

    async def read(self, body: ReadRequestTupleKey, options: Options = None) -> ReadResponse:
        del body, options
        return ReadResponse(tuples=[], continuation_token="")

    async def write(self, body: ClientWriteRequest, options: Options = None) -> None:
        del body, options

    async def close(self) -> None:
        return None

    def grant(self, user: str, *checks: tuple[str, str]) -> None:
        """Allow `user`, a name `principal_key` reads, each `(relation, object)` in `checks`."""
        self.allowed |= {(user_object(principal_key(user)), relation, obj) for relation, obj in checks}


class TupleStore:
    """A store that keeps every tuple the doors write and allows every check."""

    def __init__(self) -> None:
        self.tuples: set[Triple] = set()

    async def check(self, body: ClientCheckRequest, options: Options = None) -> CheckResponse:
        del body, options
        return CheckResponse(allowed=True)

    async def batch_check(self, body: ClientBatchCheckRequest, options: Options = None) -> ClientBatchCheckResponse:
        del options
        return ClientBatchCheckResponse(
            result=[
                ClientBatchCheckSingleResponse(
                    allowed=True, request=ClientTuple(user=item.user, relation=item.relation, object=item.object), correlation_id=item.correlation_id or ""
                )
                for item in body.checks
            ]
        )

    async def read(self, body: ReadRequestTupleKey, options: Options = None) -> ReadResponse:
        """The tuples on `body.object`, or every tuple when the read names no object, as OpenFGA answers."""
        del options
        held = [
            Tuple(key=TupleKey(user=u, relation=r, object=o), timestamp=datetime.now(UTC))
            for u, r, o in sorted(self.tuples)
            if body.object is None or o == body.object
        ]
        return ReadResponse(tuples=held, continuation_token="")

    async def write(self, body: ClientWriteRequest, options: Options = None) -> None:
        """Keep what is written, and refuse to delete a tuple not held, as OpenFGA does."""
        del options
        doomed = {(t.user, t.relation, t.object) for t in body.deletes or []}
        if doomed - self.tuples:
            raise _absent_delete()
        self.tuples |= {(t.user, t.relation, t.object) for t in body.writes or []}
        self.tuples -= doomed

    async def list_objects(self, body: ClientListObjectsRequest, options: Options = None) -> ListObjectsResponse:
        """Every object of the type a tuple is held on, since every check is allowed."""
        del options
        return ListObjectsResponse(objects=sorted({obj for _, _, obj in self.tuples if obj.startswith(f"{body.type}:")}))

    async def list_users(self, body: ClientListUsersRequest, options: Options = None) -> ListUsersResponse:
        """Nobody. The project door asks this to list its admins."""
        del body, options
        return ListUsersResponse(users=[])

    async def close(self) -> None:
        return None


def _absent_delete() -> ApiException:
    """What the SDK raises for a delete of an absent tuple: a 400 whose parsed body carries the structured code."""
    exc = ApiException(status=400, reason="Bad Request")
    exc.parsed_exception = ValidationErrorMessageResponse(
        code=ErrorCode.WRITE_FAILED_DUE_TO_INVALID_INPUT,
        message="cannot delete a tuple which does not exist",
    )
    return exc


def principal_key(who: str) -> str:
    """`who` when it is already a principal key; a bare name becomes the person `dex~<name>`."""
    return who if is_principal(who) else Principal(idp_id="dex", subject=who).key


def act_as(client: TestClient, who: str) -> None:
    """Make every later request on `client` authenticate as the person `who` names, through a mock verifier."""
    principal = Principal.parse(principal_key(who))
    claims = IDToken(iss="i", sub=principal.subject, aud="lance", exp=1, iat=1)
    app_of(client).state.oidc.verify.return_value = PersonPrincipal(principal=principal, claims=claims)
