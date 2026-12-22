#!/usr/bin/env bash
# Generate chart/README.md and chart/values.schema.json from chart/values.yaml's types and `# --` comments. With --check,
# fail when either committed file is stale or a value has no description.
set -euo pipefail

CHART="${CHART:-chart}"
# The pinned .localbin copy first, because another helm-docs version renders another README.
if [ -z "${HELM_DOCS:-}" ]; then
  if [ -x .localbin/helm-docs ]; then HELM_DOCS=.localbin/helm-docs; else HELM_DOCS="$(command -v helm-docs 2>/dev/null || true)"; fi
fi
[ -n "$HELM_DOCS" ] && [ -x "$HELM_DOCS" ] || { echo "!! helm-docs not found in .localbin or on PATH — run 'make bootstrap'" >&2; exit 1; }
if [ -z "${HELM_SCHEMA:-}" ]; then
  if [ -x .localbin/helm-schema ]; then HELM_SCHEMA=.localbin/helm-schema; else HELM_SCHEMA="$(command -v helm-schema 2>/dev/null || true)"; fi
fi
[ -n "$HELM_SCHEMA" ] && [ -x "$HELM_SCHEMA" ] || { echo "!! helm-schema not found in .localbin or on PATH — run 'make bootstrap'" >&2; exit 1; }

generated="$(mktemp)"
schema="$(mktemp)"
trap 'rm -f "$generated" "$schema"' EXIT
# The schema refuses, at every depth, a key values.yaml does not declare, so a misspelt value fails the render. A map
# whose keys the installer chooses opens itself with a `# @schema` annotation in values.yaml.
"$HELM_SCHEMA" --use-helm-docs --schema-root.additional-properties=false --no-additional-properties --values "$CHART/values.yaml" --output "$schema" >/dev/null
# Naming the one chart keeps helm-docs off the subcharts under chart/charts.
"$HELM_DOCS" --chart-search-root "$CHART" --chart-to-generate "$CHART" --dry-run --log-level error > "$generated"
[ -s "$generated" ] || { echo "!! helm-docs generated nothing for $CHART" >&2; exit 1; }

if [ "${1:-}" != "--check" ]; then
  cp "$generated" "$CHART/README.md"
  cp "$schema" "$CHART/values.schema.json"
  echo "wrote $CHART/README.md and $CHART/values.schema.json"
  exit 0
fi

if ! diff -q "$CHART/values.schema.json" "$schema" >/dev/null 2>&1; then
  echo "!! $CHART/values.schema.json is stale against $CHART/values.yaml — run 'make chart-docs'" >&2
  exit 1
fi
if ! diff -u "$CHART/README.md" "$generated"; then
  echo "!! $CHART/README.md is stale against $CHART/values.yaml or README.md.gotmpl — run 'make chart-docs'" >&2
  exit 1
fi
# A values row ends `| <description> |`.
undocumented="$(sed -n '/^## Values/,$p' "$generated" | grep -E '^\| .* \|  \|$' || true)"
if [ -n "$undocumented" ]; then
  echo "!! values with no '# --' description in $CHART/values.yaml:" >&2
  echo "$undocumented" | cut -d'|' -f2 >&2
  exit 1
fi
echo "chart-docs-check: $CHART/README.md and values.schema.json are current and every value is described"
