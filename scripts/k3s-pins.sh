#!/usr/bin/env bash
# Edit or check the image pins of the development estate, the committed values file that gives each image stem its tag.
#
#   k3s-pins.sh --tag <stem>=<tag>... [<file>]   set those stems' tags in the file, keeping every other pin
#   k3s-pins.sh --check-only                     fail when a stem runs more than one tag in the cluster
#
# `make k3s-up` takes its tags from the file alone and runs the check first: with one tag per stem, upgrading an estate
# that runs two would silently revert one of them. Setting a stem's tag drops its digest, which would win over the tag.
set -euo pipefail

# The Dagger test container has uv's python and no `python3` on PATH.
PY_BIN="${PY_BIN:-}"
if [ -z "$PY_BIN" ]; then
  for candidate in python3 python; do
    command -v "$candidate" >/dev/null 2>&1 && { PY_BIN="$candidate"; break; }
  done
fi
# Last, because it is the slowest and may install an environment.
[ -n "$PY_BIN" ] || { command -v uv >/dev/null 2>&1 && PY_BIN="uv run python"; }
[ -n "$PY_BIN" ] || { echo "!! k3s-pins needs a python interpreter (tried python3, python, uv run python)" >&2; exit 1; }

# The deployed estate, unless the caller names another context.
: "${RASK_EXPECT_CONTEXT:=default}"
export RASK_EXPECT_CONTEXT

KUBECONFIG="${KUBECONFIG:-$HOME/.kube/k3s.yaml}"
CHECK_ONLY=""
TAGS=()
if [[ "${1:-}" == "--check-only" ]]; then CHECK_ONLY=1; shift; fi
while [[ "${1:-}" == "--tag" ]]; do
  [[ "${2:-}" =~ ^[a-z0-9][a-z0-9-]*=[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || { echo "!! --tag takes <stem>=<tag>, got '${2:-}'" >&2; exit 2; }
  TAGS+=("$2"); shift 2
done
OUT="${1:-deploy/values-live-pins.yaml}"

# shellcheck disable=SC2016 # a Python program, read by python and not by the shell
emit_pins='
import json, sys

def block(label, mapping):
    if not mapping:
        return f"  {label}: {{}}\n"
    lines = "".join(f"    {k}: {json.dumps(v)}\n" for k, v in sorted(mapping.items()))
    return f"  {label}:\n{lines}"

def emit(tags, digests):
    sys.stdout.write(
        "# Written by scripts/k3s-pins.sh: the image tags the development estate runs. Set one with `make k3s-pins TAGS=`.\n"
        "image:\n" + block("tags", tags) + block("digests", digests)
    )
'

if [[ ${#TAGS[@]} -eq 0 && -z "$CHECK_ONLY" ]]; then
  echo "!! name the builds: --tag <stem>=<tag> (make k3s-pins TAGS=\"<stem>=<tag> ...\"); the pins are what git declares, never read back from the cluster" >&2
  exit 2
fi
if [[ ${#TAGS[@]} -gt 0 ]]; then
  trap 'rm -f "$OUT.tmp"' EXIT
  $PY_BIN -c "$emit_pins"'
import re
tags, digests, section = {}, {}, None
for line in open(sys.argv[1]).read().splitlines() if sys.argv[1] else []:
    head = re.fullmatch(r"  (tags|digests):(.*)", line)
    if head:
        section = {"tags": tags, "digests": digests}[head.group(1)]
        continue
    entry = re.fullmatch(r"    ([a-z0-9][a-z0-9-]*): (\".*\")", line)
    if entry and section is not None:
        section[entry.group(1)] = json.loads(entry.group(2))
for pair in sys.argv[2:]:
    stem, tag = pair.split("=", 1)
    tags[stem] = tag
    digests.pop(stem, None)
emit(tags, digests)
' "$([[ -f "$OUT" ]] && echo "$OUT")" "${TAGS[@]}" > "$OUT.tmp"
  mv "$OUT.tmp" "$OUT"
  echo ">> set ${TAGS[*]} in $OUT"
  exit 0
fi
KUBECTL="${KUBECTL:-kubectl}"
# Named here because the context's own namespace may hold no workload, and the check would then pass without checking.
NS=(--namespace "${RELEASE_NAMESPACE:-default}")

# shellcheck disable=SC2016 # a Python program, read by python and not by the shell
"$KUBECTL" "${NS[@]}" get deploy,statefulset -o json | $PY_BIN -c '
import json, sys

# image stem -> {tag or digest: the workloads that run it}
running = {}
for item in json.load(sys.stdin)["items"]:
    # A fixture in this namespace (the NATS bus) belongs to its own release, and so does its image tag.
    if (item["metadata"].get("annotations") or {}).get("meta.helm.sh/release-name", "rask") != "rask":
        continue
    for container in item["spec"]["template"]["spec"].get("containers", []):
        image = container["image"]
        # The images this repository builds are bare (side-loaded) or in the local registry. The chart names the others.
        registry = image.split("/", 1)[0] if "/" in image else ""
        if registry and not registry.startswith(("localhost", "172.")):
            continue
        name = image.rsplit("/", 1)[-1]
        stem, _, version = name.partition("@" if "@" in name else ":")
        if version:
            running.setdefault(stem, {}).setdefault(version, []).append(item["metadata"]["name"])

split = {stem: versions for stem, versions in sorted(running.items()) if len(versions) > 1}
if split:
    sys.stderr.write("ERROR: these image stems run more than one tag, and the chart has one tag per stem:\n\n")
    for stem, versions in split.items():
        sys.stderr.write("  " + stem + "\n")
        for version, workloads in sorted(versions.items()):
            sys.stderr.write("    " + version + "  <- " + ", ".join(sorted(workloads)) + "\n")
    sys.stderr.write("\nBuild one image from a commit that carries every change, roll the whole stem, then run this again.\n")
    sys.exit(1)

sys.stderr.write("stems converged: " + str(len(running)) + " first-party images, one tag each\n")
'
