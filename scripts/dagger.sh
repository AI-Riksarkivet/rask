#!/usr/bin/env bash
# Run the Dagger CLI at dagger.json's version, on the engine `make dagger-engine` starts.
#
#   scripts/dagger.sh call lint        any Dagger command
#   scripts/dagger.sh --path           fetch the CLI if it is missing, and print its path
#
# An upgrade moves dagger.json's engineVersion and the two digests below together (the release's checksums.txt).
#
# The engine is always named, because a CLI given none starts its own and removes every `dagger-engine-*` container on
# the host, other repositories' too (v1.0.0). DAGGER_ENGINE chooses another; `image://` lets the CLI start its own, for a
# fresh runner.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
version="$(sed -n 's/.*"engineVersion": *"v\([^"]*\)".*/\1/p' "$root/dagger.json")"
[[ -n "$version" ]] || { echo "!! no engineVersion read from $root/dagger.json" >&2; exit 1; }
cli="$root/.localbin/dagger-$version"

fetch_cli() {
  local arch sha256 work
  case "$(uname -m)" in
    x86_64) arch=amd64 sha256=c904337c5b2bb118dfbb56531a36e927bc32310211a13550c2c23bcb2de7db9d ;;
    aarch64) arch=arm64 sha256=3bd21392876d756babee16db158187a142f774a9c30f74a6cd04f4c5994053b0 ;;
    *) echo "!! no pinned Dagger CLI digest for $(uname -m)" >&2; return 1 ;;
  esac
  echo ">> fetching the Dagger CLI v$version into .localbin" >&2
  mkdir -p "$root/.localbin"
  work="$(mktemp -d "$root/.localbin/.dagger.XXXXXX")"
  if curl -fsSL -o "$work/archive" "https://dl.dagger.io/dagger/releases/$version/dagger_v${version}_linux_${arch}.tar.gz" \
    && echo "$sha256  $work/archive" | sha256sum --check --strict --status - \
    && tar -xzf "$work/archive" -C "$work" dagger; then
    # Renamed into place, so two calls at once leave one whole file.
    chmod 0755 "$work/dagger" && mv -f "$work/dagger" "$cli" && rm -rf "$work"
    return 0
  fi
  rm -rf "$work"
  echo "!! the Dagger CLI v$version could not be fetched, or its archive does not match the digest pinned in scripts/dagger.sh" >&2
  return 1
}

[[ -x "$cli" ]] || fetch_cli
if [[ "${1:-}" == "--path" ]]; then echo "$cli"; exit 0; fi

export DAGGER_ENGINE="${DAGGER_ENGINE:-container+docker://${DAGGER_ENGINE_NAME:-rask-dagger-engine}}"
exec "$cli" "$@"
