"""A service with authentication off refuses to start unless its environment says that is meant.

With authentication off every route is open to anyone who reaches the port, and off is the default outside the chart.
"""

import pytest

from lakehouse.governed.settings import assert_authentication_configured


def test_a_service_with_auth_on_starts() -> None:
    assert_authentication_configured(oidc_enabled=True, insecure_allow_unauthenticated=False)


def test_the_ambiguous_case_refuses_to_start() -> None:
    """Neither variable is set: the refusal names both, the one that turns authentication on and the one that waives it."""
    with pytest.raises(RuntimeError) as excinfo:
        assert_authentication_configured(oidc_enabled=False, insecure_allow_unauthenticated=False)

    message = str(excinfo.value)
    assert "RASK_INSECURE_ALLOW_UNAUTHENTICATED" in message, "the refusal must name the escape, or an operator cannot act on it"
    assert "RASK_OIDC_ENABLED" in message, "the refusal must name the fix, not only the escape"
