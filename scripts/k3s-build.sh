#!/usr/bin/env bash
# Build the images git pins for the development estate that the dev registry does not hold, each from the commit its tag
# names, and push them there. Needs `make dev-registry` and `make dagger-engine`.
set -euo pipefail
cd "$(dirname "$0")/.."

# One registry, by the address this host and k3s reach it at, and by the one Dagger's engine does: in the engine's
# container `localhost` is the engine.
PULL="${K3S_REGISTRY:-localhost:5000}"
PUSH="${DAGGER_REGISTRY_HOST:-172.17.0.1:5000}"
MANIFESTS="application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"

# pin <file> <key>: the value of the file's first `<key>: <value>` line.
pin() { sed -n "/^ *$2: /{s/^[^:]*: *//;s/\"//g;p;q}" "$1"; }

signer="$(pin deploy/fixtures/nats/chart/values.yaml image)"
# <image> <dockerfile stem> <tag>
images="lance-rest-catalog rest-catalog $(pin deploy/values-live-pins.yaml lance-rest-catalog)
web-console frontend $(pin deploy/values-live-pins.yaml web-console)
lance-operator operator $(pin deploy/operator/values-local.yaml tag)
bus-signer bus-signer ${signer##*:}"

curl -fsS -o /dev/null "http://$PULL/v2/" || { echo "!! no registry answers at $PULL: run make dev-registry" >&2; exit 1; }

trees="$(mktemp -d)"
trap 'rm -rf "$trees"' EXIT
while read -r image stem tag; do
  [ -n "$tag" ] || { echo "!! git pins no tag for $image" >&2; exit 1; }
  if curl -fsS -o /dev/null -H "Accept: $MANIFESTS" "http://$PULL/v2/$image/manifests/$tag" 2>/dev/null; then
    echo ">> $image:$tag is in the registry"
    continue
  fi
  commit="$(git rev-parse --verify --quiet "$tag^{commit}")" || {
    echo "!! $image is pinned at $tag, which is no commit of this clone: fetch its full history, or pin a build of a commit" >&2
    exit 1
  }
  if [ ! -d "$trees/$commit" ]; then
    mkdir "$trees/$commit"
    git archive "$commit" | tar -x -C "$trees/$commit"
  fi
  # </dev/null, or dagger would read the rest of the list.
  VCS_REF="$commit" bash scripts/dagger-image.sh --name "$stem" --src "$trees/$commit" --push "$PUSH/$image:$tag" </dev/null
done <<<"$images"
