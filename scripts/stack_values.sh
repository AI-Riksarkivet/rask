# shellcheck shell=bash
# The values every lane installs rask with, sourced by the lanes' scripts.
# Expects RELEASE; sets BASE_A, BASE_B, ADMIN_PRINCIPAL and HELM_SET.

# The two buckets the multi-base suite spreads a table's fragments across.
BASE_A="s3://mb-a"
BASE_B="s3://mb-b"
# The suites sign in as alice and create projects, which needs a grant on the estate that only `auth.bootstrapAdmin` gives
# her. The script needs PyYAML alone, so the workspace is not synced for it.
ADMIN_PRINCIPAL="$(uv run --no-project --with pyyaml python "$(dirname "${BASH_SOURCE[0]}")/dex_principal.py" alice@example.com)"
# shellcheck disable=SC2034 # read by the sourcing script
HELM_SET=(
  --set image.localImages=true
  -f "$(dirname "${BASH_SOURCE[0]}")/../deploy/values-e2e-suites.yaml"
  --set-string nats.url=nats://rask-nats:4222
  --set auth.enabled=true
  --set-string auth.oidc.issuer=http://rask-dex:5556/dex
  --set-string "auth.bootstrapAdmin=$ADMIN_PRINCIPAL"
  --set-json "catalog.multibase.dataBases=[\"$BASE_A\",\"$BASE_B\"]"
  --set observability.enabled=false
  --set maintenance.enabled=true
  # A lane's cluster runs no Gateway.
  --set route.enabled=false
)
