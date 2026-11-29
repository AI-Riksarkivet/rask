"""Every pod that dials the catalog's database verifies the platform's Postgres by its certificate, and dials the
development fixture, which serves no TLS inside the namespace, plain ([[LH-614]], ADR 0220, ADR 0230 §8).

The catalog, maintenance and the migration Job dial it `verify-full`, against the image's trust store or the CA
`postgres.tls.ca` names, which each of them mounts. A real deployment refuses the fixture (`prod-credentials.yaml`), so
it dials the platform's server verified by construction (the chart's own OpenFGA's hop:
`test_the_chart_runs_no_postgres_and_names_the_one_its_openfga_uses.py`). A CA named where a dialler cannot read it,
beside the fixture or beside the chart's own OpenFGA or the development store, neither of which can mount it, is refused
at render.
"""

import subprocess

import pytest

from tests.chart.chart_render import DEFAULT_ARGS, PROD_ARGS, REPO, containers, env_of, pod_template, render, render_chart_text


_PRIVATE_CA = ("--set-string", "postgres.tls.ca.configMap=platform-postgres-ca", "--set-string", "postgres.tls.ca.key=ca.pem")
_CHARTS_OWN_OPENFGA = (
    *("--set", "openfga.enabled=true", "--set-string", "auth.fgaApiUrl="),
    *("--set-string", "openfga.podAnnotations.rask\\.dev/openfga-datastore=pg.example.com:5432/openfga"),
)


def _dialling(*args: str) -> tuple[set[tuple[str | None, str | None, tuple[str, ...]]], set[tuple[str, str]]]:
    """How each container that dials the catalog's database holds TLS (its mode, its root, where it mounts the CA), and
    the CA each such pod's volume reads (ConfigMap, key)."""
    chart = render(*args)
    held = {
        (
            env_of(container).get("RASK_DATABASE_SSLMODE"),
            env_of(container).get("RASK_DATABASE_SSLROOTCERT"),
            tuple(mount["mountPath"] for mount in container.get("volumeMounts") or [] if mount["name"] == "postgres-ca"),
        )
        for _, _, container in containers(chart)
        if "RASK_DATABASE_HOST" in env_of(container)
    }
    volumes = {
        (volume["configMap"]["name"], item["key"])
        for doc in chart
        if (template := pod_template(doc)) is not None
        for volume in template["spec"].get("volumes") or []
        if volume["name"] == "postgres-ca"
        for item in volume["configMap"]["items"]
    }
    return held, volumes


def test_every_pod_verifies_the_platforms_postgres_and_dials_the_development_one_plain() -> None:
    fixture = _dialling(*DEFAULT_ARGS)
    platform = _dialling(*PROD_ARGS)
    private_ca = _dialling(*PROD_ARGS, *_PRIVATE_CA)

    assert (fixture, platform, private_ca) == (
        ({("disable", None, ())}, set()),
        ({("verify-full", "system", ())}, set()),
        ({("verify-full", "/etc/rask/postgres-ca/ca.crt", ("/etc/rask/postgres-ca",))}, {("platform-postgres-ca", "ca.pem")}),
    )


@pytest.mark.parametrize(
    ("args", "refusal"),
    [
        pytest.param((*DEFAULT_ARGS, *_PRIVATE_CA), "postgres.tls.ca names the CA of the platform's Postgres", id="beside-the-development-postgres"),
        pytest.param(
            (*PROD_ARGS, *_CHARTS_OWN_OPENFGA, *_PRIVATE_CA),
            "postgres.tls.ca names a private CA for the platform's Postgres, which the chart's own OpenFGA",
            id="beside-the-charts-own-openfga",
        ),
    ],
)
def test_a_postgres_ca_a_dialler_cannot_read_is_refused(args: tuple[str, ...], refusal: str) -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_chart_text(REPO / "chart", *args)
    assert refusal in refused.value.stderr
