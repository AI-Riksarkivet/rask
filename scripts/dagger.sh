#!/usr/bin/env bash
# The Dagger CLI this repository's module runs on, against the engine `make dagger-engine` starts.
#
#   scripts/dagger.sh call lint        any Dagger command, as `dagger` itself takes it
#   scripts/dagger.sh --path           only make sure the CLI is here, and print where (CI links it onto PATH)
#
# THE CLI IS THE REPOSITORY'S, NOT THE HOST'S. A host has one `dagger` on PATH while its repositories pin different
# releases, and a module loads only on an engine at least as new as the release it names. So this one is the release
# dagger.json names, kept in .localbin under its version and held to the digest below. An upgrade moves dagger.json's
# engineVersion and the two digests together (the release's checksums.txt lists them); a digest left behind fails here.
#
# THE ENGINE IS ALWAYS NAMED. A CLI given no engine starts one of its own and removes every container called
# `dagger-engine-*` on the host, other repositories' engines among them (engine/client/drivers/container.go, v1.0.0:
# `collectLeftoverEngines`). Rask's is therefore named outside that prefix, and a call that finds it stopped fails.
# DAGGER_ENGINE, Dagger's own variable, chooses another; `image://` is the CLI's own engine, for a fresh runner.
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
    # Renamed into place, so two calls that both find it missing leave one whole file.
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
