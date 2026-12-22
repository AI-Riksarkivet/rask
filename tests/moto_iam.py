"""moto judging every request by its caller's IAM policy, for a claim about which identity reads or writes the store."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import pytest
from moto import settings as moto_settings
from moto.core.authorization import ActionAuthenticatorMixin
from moto.iam.access_control import IAMRequestBase


@contextmanager
def iam_enforced() -> Generator[None]:
    """Enforce IAM on every moto server of this process during the block. Create the users and roles before entering it.

    Policies are judged and signatures are not: moto 5.2.2 answers `SignatureDoesNotMatch` to the object_store client's
    list requests, so no Lance write could land. The access key id still decides whose policy applies.

    `AssumeRoleWithWebIdentity` is let through unsigned, as on AWS, because moto 5.2.2 answers it 500. The session it
    issues is held to its role's policy.
    """
    gate = ActionAuthenticatorMixin._authenticate_and_authorize_normal_action  # noqa: SLF001 — moto publishes no seam for this

    def _as_aws_gates(self: Any, resource: str = "*") -> None:  # noqa: ANN401 — the moto response class the mixin is mixed into
        if self._get_action() != "AssumeRoleWithWebIdentity":
            gate(self, resource)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(IAMRequestBase, "check_signature", lambda _self: None)
        patch.setattr(ActionAuthenticatorMixin, "_authenticate_and_authorize_normal_action", _as_aws_gates)
        patch.setattr(moto_settings, "INITIAL_NO_AUTH_ACTION_COUNT", 0)
        yield
