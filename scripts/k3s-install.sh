#!/usr/bin/env bash
# Install k3s and helm for the development estate, make kubectl and helm usable without sudo, and switch on the
# development Gateway (k3s's Traefik). `make k3s-up` installs the rest. Safe to run again. Run it as the user who will use
# the cluster; it calls sudo itself.
#
# For a GPU, install nvidia-container-toolkit first, so k3s finds the nvidia containerd runtime.
set -euo pipefail

# The user's copy is the one the Makefile and scripts/helm.sh read. The credential is cluster-admin, so both files are
# 0600.
K3S_KUBECONFIG="/etc/rancher/k3s/k3s.yaml"
USER_KUBECONFIG="$HOME/.kube/k3s.yaml"
if [ "$(id -u)" -eq 0 ]; then
  echo "!! run this as the user who will use the cluster, not as root: it copies the admin kubeconfig into that user's ~/.kube" >&2
  exit 1
fi

# inotify instances are counted per user, and each container costs root one, so about 60 pods reach the usual default of
# 128. The next process to ask then fails: the Dagger engine's dnsmasq exits, and every build fails to resolve github.com.
# These are the values kind documents for a node.
echo ">> [0/2] inotify limits"
printf 'fs.inotify.max_user_instances = 8192\nfs.inotify.max_user_watches = 524288\n' | sudo tee /etc/sysctl.d/90-rask-inotify.conf >/dev/null
sudo sysctl -q --load=/etc/sysctl.d/90-rask-inotify.conf

echo ">> [1/2] k3s"
# The installer checks the k3s binary it fetches against that release's published sha256sum.
K3S_VERSION="v1.36.4+k3s1"
K3S_INSTALLER_SHA256="46177d4c99440b4c0311b67233823a8e8a2fc09693f6c89af1a7161e152fbfad"
if ! command -v k3s >/dev/null 2>&1; then
  installer="$(mktemp)"
  curl -fsSL -o "$installer" "https://raw.githubusercontent.com/k3s-io/k3s/${K3S_VERSION/+/%2B}/install.sh"
  echo "$K3S_INSTALLER_SHA256  $installer" | sha256sum --check --strict -
  INSTALL_K3S_VERSION="$K3S_VERSION" sh "$installer"
  rm -f "$installer"
fi
sudo k3s kubectl get nodes

# k3s sets the file's mode again at every start (`--write-kubeconfig-mode`, default 0600), so a unit that names a wider one
# is reported. It is not changed here, because that restarts the cluster. The copy holds a client certificate k3s renews
# within 90 days of its expiry: run this script again to refresh it.
sudo chmod 0600 "$K3S_KUBECONFIG"
unit_mode="$(sed -n "/--write-kubeconfig-mode/{n;s/[^0-7]//gp}" /etc/systemd/system/k3s.service 2>/dev/null || true)"
if [ -n "$unit_mode" ] && [ "$((8#$unit_mode))" -ne "$((8#600))" ]; then
  echo "!! /etc/systemd/system/k3s.service writes $K3S_KUBECONFIG with mode $unit_mode at every start; drop its --write-kubeconfig-mode" >&2
fi
install -d -m 0700 "$HOME/.kube"
sudo install -m 0600 -o "$(id -u)" -g "$(id -g)" "$K3S_KUBECONFIG" "$USER_KUBECONFIG"

# k3s applies the files in this directory at every start, so the setting outlives a k3s upgrade.
sudo install -m 0644 "$(dirname "$0")/../deploy/k3s/traefik-gateway.yaml" /var/lib/rancher/k3s/server/manifests/traefik-gateway.yaml

echo ">> [2/2] helm"
# The version and digest are read from .dagger/charts.go (helmVersion, helmSHA256).
if command -v helm >/dev/null 2>&1; then
  if ! helm upgrade --help | grep -e --take-ownership >/dev/null; then
    echo "!! $(command -v helm) is $(helm version --short), and make k3s-up needs 3.17 or newer: update it, or remove it and run this again" >&2
    exit 1
  fi
else
  case "$(uname -m)" in
    x86_64) arch=amd64 ;;
    aarch64) arch=arm64 ;;
    *) echo "!! no pinned helm digest for $(uname -m)" >&2; exit 1 ;;
  esac
  pins="$(dirname "$0")/../.dagger/charts.go"
  HELM_VERSION="$(sed -n 's/^const helmVersion = "\(.*\)"$/\1/p' "$pins")"
  sum="$(sed -n "s/^[[:space:]]*\"$arch\": \"\([0-9a-f]\{64\}\)\",\$/\1/p" "$pins")"
  [ -n "$HELM_VERSION" ] && [ -n "$sum" ] || { echo "!! no helm pin for $arch in $pins" >&2; exit 1; }
  archive="$(mktemp)"
  curl -fsSL -o "$archive" "https://get.helm.sh/helm-v${HELM_VERSION}-linux-${arch}.tar.gz"
  echo "$sum  $archive" | sha256sum --check --strict -
  tar -xzf "$archive" -C /tmp "linux-${arch}/helm"
  sudo install -m 0755 "/tmp/linux-${arch}/helm" /usr/local/bin/helm
  rm -rf "$archive" "/tmp/linux-${arch}"
fi

echo "bootstrap done. Next: make dev-registry dagger-engine k3s-build k3s-up k3s-operator k3s-tenants"
echo "The make targets read $USER_KUBECONFIG; export KUBECONFIG=$USER_KUBECONFIG for kubectl and helm by hand."
