#!/usr/bin/env bash
# fetch_pinned.sh URL OUT: download URL to OUT if its sha256 is the one scripts/toolchain.sha256 pins for that exact URL.
# Otherwise it fails and writes nothing to OUT.
set -euo pipefail
url="$1"
out="$2"
pins="$(dirname "$0")/toolchain.sha256"
want="$(awk -v url="$url" '$2 == url { print $1 }' "$pins")"
[ -n "$want" ] || { echo "!! no pinned digest for $url in $pins" >&2; exit 1; }
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
curl -fsSL -o "$tmp" "$url"
# macOS has shasum and no sha256sum.
got="$({ sha256sum "$tmp" 2>/dev/null || shasum -a 256 "$tmp"; } | awk '{ print $1 }')"
[ "$got" = "$want" ] || { echo "!! $url is $got, not its pinned $want" >&2; exit 1; }
mv "$tmp" "$out"
trap - EXIT
