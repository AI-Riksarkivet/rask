"""The External Secrets manifests name an API version the operator serves; a cluster refuses any other."""

from tests.chart.chart_render import render


#: The operator still defines `v1beta1`, which older documentation shows, and does not serve it.
SERVED = "external-secrets.io/v1"


def _rendered_eso() -> list[dict]:
    docs = render("--set", "image.localImages=true", "--set-string", "auth.oidc.issuer=http://localhost:8080/dex")
    return [d for d in docs if d.get("kind") in {"ExternalSecret", "SecretStore", "ClusterSecretStore"}]


def test_every_eso_document_names_the_served_api() -> None:
    docs = _rendered_eso()
    assert docs, "the render has no ESO documents — this gate sees nothing to check"
    wrong = sorted({f"{d['kind']}/{d['metadata']['name']}={d['apiVersion']}" for d in docs if d["apiVersion"] != SERVED})
    assert not wrong, f"these name an apiVersion the operator does not serve, so the cluster refuses them: {wrong}"
