"""A table a service creates is owned by its project's admins, never by the service.

Ownership is decided on the principal's type, which only the service-account verifier may set to `ServicePrincipal`.
"""

import pytest
from pydantic import ValidationError

from catalog.api.authz.context import AuthzContext
from lakehouse.governed.machine_identity import ServicePrincipal
from tests.callers import person
from tests.catalog_settings import governed_settings


def test_the_context_keeps_the_principal_the_authenticator_built_and_builds_none_itself() -> None:
    """A dict of a principal's fields is refused, since no verifier built it."""
    service = ServicePrincipal.for_account("system:serviceaccount:default:rask-sa-pipeline")
    bob = person("bob")

    kept = [AuthzContext(client=None, settings=governed_settings(), token=caller).token for caller in (service, bob)]

    assert [k is c for k, c in zip(kept, (service, bob), strict=True)] == [True, True]
    with pytest.raises(ValidationError):
        AuthzContext(client=None, settings=governed_settings(), token=service.model_dump())
