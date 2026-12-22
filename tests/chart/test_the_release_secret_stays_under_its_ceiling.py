"""The rendered manifest stays inside a budget: Helm keeps each release in one Secret, and Kubernetes refuses one past 1 MiB.

Every upgrade is then refused, and no setting raises the limit. Helm copies a `#` comment of a template into the manifest
and strips a `{{/* */}}` one. The Secret also holds the chart's source and its hooks, which this does not measure.
"""

import gzip

from tests.chart.chart_render import DEFAULT_ARGS, render_text


#: Gzipped bytes the default render's manifest may take, about 18% above its size (25,378).
MANIFEST_GZIP_BUDGET = 30_000


def _manifest() -> str:
    """Helm's raw output: one rebuilt from parsed documents would have lost the comments Helm stores."""
    return render_text(*DEFAULT_ARGS)


def test_the_rendered_manifest_fits_its_gzip_budget() -> None:
    size = len(gzip.compress(_manifest().encode(), 9))

    assert size <= MANIFEST_GZIP_BUDGET, (
        f"the rendered manifest gzips to {size:,} bytes against a budget of {MANIFEST_GZIP_BUDGET:,}. "
        "Helm's release Secret is capped at 1,048,576 bytes by etcd and cannot be raised; at 99.35% of it "
        "every `helm upgrade` was refused. Convert `#` comments in templates to `{{/* */}}` — the prose "
        "stays in the file and stops being copied into the manifest."
    )
