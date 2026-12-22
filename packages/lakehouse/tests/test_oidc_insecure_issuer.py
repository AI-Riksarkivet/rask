"""An `http://` issuer must fail at STARTUP, not as a 401 on every request.

`_require_https` refuses at VERIFY time, so with it alone an operator who ships `RASK_OIDC_ISSUER=http://…` without
`RASK_OIDC_ALLOW_INSECURE` gets a pod that reports healthy and then refuses every bearer, valid or not, from the first
request on. `GovernedAuthSettings` knows the scheme when it is built, so its validators refuse it there.

`_require_https` is the runtime backstop: `jwks_uri` comes from discovery, so the settings cannot see it, and that path
can only be caught at verify time, where it is logged.
"""

import logging

import pytest
from pydantic_settings import BaseSettings, SettingsConfigDict

from lakehouse.governed.settings import GovernedAuthSettings


class _Governed(BaseSettings, GovernedAuthSettings):
    """A minimal concrete carrier for the mixin.

    `GovernedAuthSettings` is deliberately a plain mixin rather than a settings class of its own, so a
    test cannot instantiate it directly. Mixing it into a bare `BaseSettings` exercises the validator
    without dragging in one service's whole config — and keeps this a test of the SHARED rule rather
    than of whichever service happened to be imported.
    """

    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, extra="ignore")


def _settings(**over: object) -> _Governed:
    base = {
        "RASK_OIDC_ENABLED": True,
        "RASK_OIDC_ISSUER": "https://issuer.test",
        "RASK_OIDC_AUDIENCE": "rask",
        "RASK_OIDC_IDP_ID": "dex",
        "RASK_OIDC_CONNECTORS": {"local": "dex"},
    }
    return _Governed.model_validate({**base, **over})


def test_the_check_is_skipped_when_oidc_is_off() -> None:
    """An issuer nobody verifies against is not a misconfiguration."""
    assert _Governed.model_validate({"RASK_OIDC_ENABLED": False, "RASK_OIDC_ISSUER": "http://x"}) is not None


@pytest.mark.parametrize(
    ("over", "refusal"),
    [
        pytest.param({"RASK_OIDC_IDP_ID": None}, "RASK_OIDC_IDP_ID is required", id="no-idp-id-names-anyone"),
        pytest.param({"RASK_OIDC_CONNECTORS": {}, "RASK_OIDC_IDP_ID": "kubernetes"}, "a machine identity's idp id", id="the-issuer-claims-the-clusters-idp-id"),
        pytest.param({"RASK_OIDC_CONNECTORS": {}, "RASK_OIDC_IDP_ID": "corp-client"}, "a machine identity's idp id", id="the-issuer-claims-a-clients-idp-id"),
        pytest.param({"RASK_OIDC_SUBJECT_CLAIMS": ["oid"]}, "never read beside a Dex connector map", id="subject-claims-a-dex-connector-map-never-reads"),
        pytest.param({"RASK_OIDC_CONNECTORS": {}, "RASK_OIDC_SUBJECT_CLAIMS": []}, "name no claim", id="subject-claims-naming-none"),
        pytest.param({"RASK_OIDC_CONNECTORS": {}, "RASK_OIDC_SUBJECT_CLAIMS": ["  "]}, "name no claim", id="a-subject-claim-of-spaces"),
        pytest.param({"RASK_OIDC_CONNECTORS": {"local": "kubernetes"}}, "a machine identity's idp id", id="a-connector-claims-the-clusters-idp-id"),
        pytest.param({"RASK_OIDC_CONNECTORS": {"local": "Corp~1"}}, "no principal can carry", id="an-idp-id-outside-the-grammar"),
        pytest.param({"RASK_OIDC_PROVIDERS": [{"issuer": "https://issuer.test/", "idp_id": "corp"}]}, "named as an issuer twice", id="one-issuer-named-twice"),
        pytest.param(
            {"RASK_OIDC_PROVIDERS": [{"issuer": "https://partner.test", "idp_id": "corp", "connectors": {"ldap": "dex"}}]},
            "named by https://issuer.test and https://partner.test",
            id="two-issuers-name-one-idp-id",
        ),
        pytest.param({"RASK_OIDC_ISSUER": "http://issuer.test"}, "must use HTTPS", id="the-issuer-over-http"),
        pytest.param({"RASK_OIDC_PROVIDERS": [{"issuer": "http://partner.test", "idp_id": "corp"}]}, "must use HTTPS", id="a-further-issuer-over-http"),
        pytest.param({"RASK_OIDC_CLIENT_MARKER": {"claim": "sub"}}, "a claim every token carries", id="a-client-marker-every-token-carries"),
        pytest.param(
            {"RASK_SA_ISSUER": "https://issuer.test/", "RASK_SA_AUDIENCE": "rask-catalog"}, "name one issuer", id="the-cluster-and-the-idp-named-as-one-issuer"
        ),
    ],
)
def test_settings_no_bearer_could_pass_are_refused_at_construction(over: dict[str, object], refusal: str) -> None:
    """Each is refused when the settings are built, not met one request at a time: an issuer verified over http answers
    401 to every bearer. A caller is the principal its issuer's rule names ([[XC-214]], ADR 0208): the issuer's idp id, or
    the one their Dex connector maps to. No idp id, or one no principal can carry, answers 401 to every person; subject
    claims the connector rule never reads leave which one names a person to the reader; an idp id a machine carries
    (`kubernetes`, any `-client`) makes people machines; one issuer named twice, or one idp id named by two issuers, puts
    two rules or two issuers' people in one namespace; and one issuer named for both people and the cluster routes every
    person's token as a service account's."""
    with pytest.raises(ValueError, match=refusal):
        _settings(**over)


def test_the_runtime_backstop_logs_what_its_comment_promises(caplog: pytest.LogCaptureFixture) -> None:
    """`jwks_uri` comes from DISCOVERY, so settings cannot see it and only verify time can catch it.
    That path keeps the check — and now actually logs, which is what the comment always claimed."""
    from lakehouse.governed import oidc

    with caplog.at_level(logging.WARNING), pytest.raises(Exception, match="HTTPS"):
        oidc._require_https("http://idp.internal/jwks", label="jwks_uri", allow_insecure=False)

    assert "oidc_insecure_url" in caplog.text, (
        "the comment says the failure is 'logged distinctly' and nothing was logged — a Lance door's 503 redacts it, so only the log names the setting"
    )
