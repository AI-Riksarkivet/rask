#!/usr/bin/env bash
# Install the development image registry and point k3s's containerd at it, once per host. Safe to run again. It needs sudo
# and restarts k3s.
set -euo pipefail

# The deployed estate, unless the caller names another context.
: "${RASK_EXPECT_CONTEXT:=default}"
export RASK_EXPECT_CONTEXT


ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REG_PORT="${REG_PORT:-5000}"
REGFILE=/etc/rancher/k3s/registries.yaml

echo ">> installing the registry fixture on :$REG_PORT"
bash "$ROOT/scripts/fixtures.sh" registry -- --set "port=$REG_PORT"

# The registry speaks plain HTTP, which containerd uses only where it is configured to.
echo ">> writing $REGFILE"
sudo mkdir -p "$(dirname "$REGFILE")"
sudo tee "$REGFILE" >/dev/null <<EOF
mirrors:
  "localhost:${REG_PORT}":
    endpoint:
      - "http://localhost:${REG_PORT}"
configs:
  "localhost:${REG_PORT}":
    tls:
      insecure_skip_verify: true
EOF

# Workloads keep running through the restart.
#
# Do not test for the unit with `systemctl list-unit-files | grep -q`: grep exits at its first match, systemctl can then
# die of SIGPIPE, and pipefail turns the match into a failure.
echo ">> restarting k3s to pick up the registry config"
if systemctl cat k3s.service >/dev/null 2>&1; then
  sudo systemctl restart k3s
  echo ">> waiting for the k3s API server to come back"
  for _ in $(seq 1 60); do
    if sudo k3s kubectl get --raw='/readyz' >/dev/null 2>&1; then break; fi
    sleep 2
  done
  sudo k3s kubectl get --raw='/readyz' >/dev/null 2>&1 || {
    echo "!! k3s did not become ready within 120s after restart — check 'systemctl status k3s'"; exit 1; }
else
  # A k3d cluster reads no host registries.yaml: its registry is configured with `k3d registry create`.
  echo "!! k3s is not a systemd service here."
  echo "   $REGFILE has been written but is NOT loaded — restart k3s however you run it,"
  echo "   then re-run this script."
  exit 1
fi

if curl -fsS "http://localhost:${REG_PORT}/v2/" >/dev/null 2>&1; then
  echo ">> registry responding on localhost:${REG_PORT}"
else
  echo "!! the registry fixture is installed but http://localhost:${REG_PORT}/v2/ did not answer"; exit 1
fi

echo ">> done. Push to localhost:${REG_PORT}/<image>:<tag>; k3s will pull it."
