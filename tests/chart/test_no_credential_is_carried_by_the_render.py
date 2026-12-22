"""The render mints no credential and takes none as a value, and a real deployment that would expose one is refused.

Helm stores every revision's render and values whole, so a credential passing through either would be kept in the clear,
outside the secret store.
"""

import re
import subprocess

import pytest
import yaml

from tests.chart.chart_render import DEFAULT_ARGS, OIDC_ARGS, PROD_ARGS, REPO, render_chart_text, render_text
from tests.chart.chart_yaml import FAST_LOADER


#: Two renders in which the development store's credentials are generated, where a template would mint one if any did.
_RENDERS = {
    "dev": DEFAULT_ARGS,
    "local": ("--set", "image.localImages=true", "-f", str(REPO / "deploy/values-local.yaml")),
}


@pytest.mark.parametrize("overlay", sorted(_RENDERS))
def test_a_cluster_less_render_mints_no_credential(overlay: str) -> None:
    """A credential a template generated would differ between two renders of one overlay."""
    first = render_chart_text(REPO / "chart", *_RENDERS[overlay])
    second = render_chart_text(REPO / "chart", *_RENDERS[overlay])

    generators = {doc["metadata"]["name"] for doc in yaml.load_all(first, Loader=FAST_LOADER) if isinstance(doc, dict) and doc.get("kind") == "Password"}
    assert generators == {
        "rask-dev-credential-object-store-secret-key",
        "rask-dev-credential-postgres-password",
        "rask-dev-credential-database-issuer-password",
    }, f"{overlay}: the dev credentials are not generated, so this would pass vacuously"
    assert first == second, f"{overlay}: two renders differ, so the render minted something the release then stores"


#: Helm's refusal of a key the schema does not declare, as two releases word it: 3.16.4, which the lanes pin
#: (`- postgres: Additional property password is not allowed`), and 3.22.0
#: (`- at '/postgres': additional properties 'password' not allowed`).
_UNDECLARED_KEY = re.compile(r"- (?:at '/)?(?P<at>\w+)'?: [Aa]dditional propert(?:y|ies) '?(?P<key>\w+)'? (?:is )?not allowed")


def test_a_credential_passed_as_a_value_is_refused_naming_it() -> None:
    """The values schema refuses every key `values.yaml` does not declare, and it declares none for a credential."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_text(*DEFAULT_ARGS, "--set-string", "postgres.password=a-password", "--set-string", "objectStore.secretKey=a-root-secret")

    refusals = {(found["at"], found["key"]) for line in refused.value.stderr.splitlines() if (found := _UNDECLARED_KEY.fullmatch(line))}
    assert refusals == {("postgres", "password"), ("objectStore", "secretKey")}, refused.value.stderr


@pytest.mark.parametrize(
    ("setting", "reason"),
    [
        pytest.param(("--set", "dex.enabled=true"), "dex.enabled=true: the development Dex", id="the-bundled-dev-idp"),
        pytest.param(("--set", "auth.enabled=false"), "auth.enabled=false: every governed door answers anyone", id="authentication-off"),
        pytest.param(("--set-string", "auth.bootstrapAdmin="), "auth.bootstrapAdmin is empty", id="no-estate-administrator"),
        pytest.param(
            ("--set-string", "image.tags.web-console=dev"),
            "ghcr.io/example/rask/web-console:dev: a first-party image at the development tag",
            id="an-image-at-the-development-tag",
        ),
        pytest.param(
            ("--set-string", "auth.fgaApiUrl=http://fga.example.com"),
            "auth.fgaApiUrl=http://fga.example.com is not https",
            id="the-platforms-openfga-over-http",
        ),
        pytest.param(
            ("--set-string", "objectStore.externalEndpoint=http://s3.example.com"),
            "objectStore.externalEndpoint=http://s3.example.com is not https",
            id="the-platforms-store-over-http",
        ),
        pytest.param(
            ("--set-string", "vending.endpoint=http://s3.example.com"), "vending.endpoint=http://s3.example.com is not https", id="the-vended-store-over-http"
        ),
        pytest.param(
            ("--set-string", "observability.export.endpoint=http://otlp.example.com:4318/v1/otlp"),
            "observability.export.endpoint=http://otlp.example.com:4318/v1/otlp is not https",
            id="the-platforms-telemetry-backend-over-http",
        ),
        pytest.param(
            ("--set-string", "openbao.externalAddr=http://vault.example.com:8200"),
            'openbao.externalAddr is "http://vault.example.com:8200": every service sends its ServiceAccount token',
            id="the-platforms-secret-store-over-http",
        ),
        pytest.param(
            ("--set-string", "nats.url=nats://bus.example.com:4222"),
            "nats.url names nats://bus.example.com:4222, which is not tls://",
            id="the-platforms-bus-in-the-clear",
        ),
        pytest.param(
            ("--set-string", "nats.url=tls://a.example.com:4222\\,nats://b.example.com:4222"),
            "nats.url names nats://b.example.com:4222, which is not tls://",
            id="one-server-of-the-bus-in-the-clear",
        ),
    ],
)
def test_a_real_deployment_refuses_what_would_expose_it(setting: tuple[str, ...], reason: str) -> None:
    """The development Dex's users and client secret are published in this repository, and each pod sends its
    ServiceAccount token to the store and the bus, which a plaintext address would show to whoever reads the path. With no
    administrator declared, every estate-wide door stays closed to everyone.
    """
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_text(*PROD_ARGS, *setting)

    assert reason in refused.value.stderr


@pytest.mark.parametrize(
    ("api", "message"),
    [
        ("external-secrets.io", "the External Secrets Operator is a prerequisite: this cluster does not serve external-secrets.io/v1"),
        ("nats.url", "NATS JetStream is a prerequisite: set nats.url"),
    ],
    ids=["external-secrets", "nats"],
)
def test_a_render_for_a_cluster_without_a_prerequisite_fails_naming_it(api: str, message: str) -> None:
    """The chart installs neither the External Secrets Operator nor the bus."""
    pairs = zip(OIDC_ARGS[::2], OIDC_ARGS[1::2], strict=True)
    without = tuple(arg for flag, value in pairs if api not in value for arg in (flag, value))
    argv = ["helm", "template", "rask", str(REPO / "chart"), *without, *DEFAULT_ARGS]
    refused = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603, S607

    assert refused.returncode != 0
    assert message in refused.stderr
