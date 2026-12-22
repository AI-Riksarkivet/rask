"""What a request is authorized with: the OpenFGA client, the settings and the caller."""

from typing import Annotated

from fastapi import Depends
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict, InstanceOf, SkipValidation

from catalog.api.dependencies import FgaClientDep, SettingsDep
from catalog.api.security import CurrentToken
from catalog.core.config import Settings
from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.governed.machine_identity import ServicePrincipal


__all__ = ["AuthzContext", "AuthzContextDep", "get_authz_context"]


class AuthzContext(BaseModel):
    """The values every authorization decision of a request is made from.

    Building one refuses nothing; `decisions.authorization` answers an unwired client 503 and a missing caller 401. The
    caller is `InstanceOf`, so a dict of its fields is never made into a principal: its type decides grants, and a
    `ServicePrincipal` owns nothing it creates.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    client: SkipValidation[OpenFgaClient | None]
    settings: SkipValidation[Settings]
    token: InstanceOf[PersonPrincipal] | InstanceOf[ServicePrincipal] | None


async def get_authz_context(settings: SettingsDep, token: CurrentToken, client: FgaClientDep) -> AuthzContext:
    """The request's `AuthzContext`."""
    return AuthzContext(client=client, settings=settings, token=token)


AuthzContextDep = Annotated[AuthzContext, Depends(get_authz_context)]
