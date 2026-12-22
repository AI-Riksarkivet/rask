"""The render refuses a blank identity value, which would otherwise fail only once a pod runs, or admit too much.

A secret-store role with no audience admits any token of its ServiceAccount. With no service-account issuer a service
refuses every service account, and logs nothing that says why.
"""

import subprocess

import pytest

from tests.chart.chart_render import REPO, render_chart_text


#: The store audience of every workload's token, one workload's store role, the audience of every pod's secret-store
#: login, and the issuer every door verifies a service's token against.
_IDENTITIES = ("objectStore.identity.audience", "objectStore.identity.roleArns.maintenance", "openbao.identity.audience", "auth.serviceAccountIssuer")

_BASE = ("--set", "image.localImages=true")


@pytest.mark.parametrize("identity", _IDENTITIES)
def test_a_blank_store_identity_fails_the_render(identity: str) -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_chart_text(REPO / "chart", *_BASE, "--set", f"{identity}=")
    assert f"{identity} names" in refused.value.stderr, refused.value.stderr[-600:]
