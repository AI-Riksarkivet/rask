#!/usr/bin/env bash
# Render the PRODUCTION overlay (values-prod.yaml) and assert its HA + security switches are actually ON.
# Nothing else in CI renders the prod overlay — the e2e jobs deploy the DEFAULT (kind) values — so without
# this a regression that silently ships the dev posture in prod (NetworkPolicy off, OpenFGA single-
# replica) sails through green. No credential is passed: the chart takes none as a value ([[XC-004]]), and
# a prod render that needed one would fail here. Run: `make prod-render-check` (or in CI). Requires helm +
# the vendored chart/charts/*.tgz.
set -euo pipefail

CHART="${CHART:-chart}"
PROD_VALUES="${PROD_VALUES:-deploy/values-prod.yaml}"

# Every value the chart's `required` guards demand before it will render at all. values-prod sets
# auth.enabled, so _helpers.tpl demands the OIDC issuer and connectors on EVERY render here, and a
# registry-qualified image.repository.
# One array, used by all four helm calls below: adding a fifth without them would fail the whole script
# at that line with no message (set -e + command substitution), which is how this reached CI red.
# Dummies on purpose: they satisfy the fail-closed guards and thereby also prove the guards do not block
# a legitimate prod render. The External Secrets Operator is a prerequisite the render checks through
# `.Capabilities`, so a cluster-less render names its API.
#
# image.repository joined this array on 2026-08-22. It became `required` in 3c909e0a (2026-08-04,
# "registry required") and NOTHING here supplied it, so all four renders died on the guard and the whole
# script exited 1 — every run, for 923 commits. It was invisible because `make prod-render-check` is
# step 6 of .dagger/charts.go's chain and step 2 had been failing on the SAME guard since the same
# commit: the gate never reached the script that would have reported it. values-prod.yaml deliberately
# does NOT pin a registry (the deployer supplies theirs), so the check must. signing.provisioned is the operator's attestation that the event-signing
# keys exist in the platform's store (templates/signing-provisioned.yaml refuses it without that), and
# nats.auth.provisioned the same for the NATS users (templates/nats-provisioned.yaml), and
# objectStore.events.provisioned that the platform's store delivers its change events to the bus
# (templates/object-store-events-provisioned.yaml). nats.url is the platform's NATS
# bus, a prerequisite values-prod leaves for the deployer to name.
# observability.export.endpoint is the platform's OTLP backend, which values-prod leaves for the deployer to name, and
# auth.oidc.connectors the idp id of each of the platform's Dex connectors ([[LH-063]]),
# auth.fgaApiUrl the platform's OpenFGA ([[XC-132]]), openbao.externalAddr its secret
# store ([[XC-149]]), postgres.externalHost the Postgres holding the catalog's database (ADR 0230), and route.parentRefs
# the platform's Gateway (ADR 0165),
# and the egress that reaches the API server, the telemetry backend, the platform's OpenFGA, its secret store, its
# Postgres, its S3, its bus and its IdP, which no URL can derive ([[XC-143]], [[XC-202]]). image.tags is the pin a released chart carries for each first-party image: the `dev`
# default names no build, which a real deployment refuses (templates/prod-credentials.yaml, [[XC-164]]).
COMMON=(--api-versions external-secrets.io/v1/ExternalSecret
        --api-versions generators.external-secrets.io/v1alpha1/VaultDynamicSecret
        --set auth.oidc.issuer=https://auth.example.com/dex
        --set auth.oidc.idpId=corp
        --set-json 'auth.oidc.connectors={"ldap":"corp"}'
        --set image.repository=ghcr.io/example/rask
        --set-string image.tags.lance-rest-catalog=1.2.3
        --set-string image.tags.web-console=1.2.3
        --set signing.provisioned=true
        --set nats.auth.provisioned=true
        --set objectStore.events.provisioned=true
        --set-string nats.url=tls://nats.example.com:4222
        --set-string observability.export.endpoint=https://otlp.example.com:4318/v1/otlp
        --set-string auth.fgaApiUrl=https://fga.example.com
        --set-string objectStore.externalEndpoint=https://s3.example.com
        --set-string openbao.externalAddr=https://vault.example.com:8200
        --set-string postgres.externalHost=pg.example.com
        --set-json 'postgres.egress=[{"to":[{"ipBlock":{"cidr":"198.51.100.40/32"}}],"ports":[{"protocol":"TCP","port":5432}]}]'
        --set-json 'openbao.egress=[{"to":[{"ipBlock":{"cidr":"198.51.100.20/32"}}],"ports":[{"protocol":"TCP","port":8200}]}]'
        --set-json 'route.parentRefs=[{"name":"edge","namespace":"edge-system"}]'
        --set-json 'networkPolicy.apiServerEgress=[{"to":[{"ipBlock":{"cidr":"192.0.2.10/32"}}],"ports":[{"protocol":"TCP","port":6443}]}]'
        --set-json 'observability.export.egress=[{"to":[{"ipBlock":{"cidr":"203.0.113.10/32"}}],"ports":[{"protocol":"TCP","port":4318}]}]'
        --set-json 'auth.fgaEgress=[{"to":[{"ipBlock":{"cidr":"198.51.100.10/32"}}],"ports":[{"protocol":"TCP","port":443}]}]'
        --set-json 'objectStore.egress=[{"to":[{"ipBlock":{"cidr":"203.0.113.20/32"}}],"ports":[{"protocol":"TCP","port":443}]}]'
        --set-json 'nats.egress=[{"to":[{"ipBlock":{"cidr":"198.51.100.30/32"}}],"ports":[{"protocol":"TCP","port":4222}]}]'
        --set-json 'auth.oidc.egress=[{"to":[{"ipBlock":{"cidr":"203.0.113.30/32"}}],"ports":[{"protocol":"TCP","port":443}]}]')
OUT="$(mktemp)"
trap 'rm -f "$OUT"' EXIT

helm template rask "$CHART" -f "$PROD_VALUES" \
  --set route.hostnames[0]=lance.example.com "${COMMON[@]}" > "$OUT"

# RENDER_ONLY=PATH keeps the production render at PATH and checks nothing: `dagger call scan-config` scans it, so the
# scan reads the configuration this check holds to its invariants and no second list of production arguments exists.
if [ -n "${RENDER_ONLY:-}" ]; then cp "$OUT" "$RENDER_ONLY"; exit 0; fi

fail() { echo "!! prod-render-check: $*" >&2; exit 1; }

# 1. Network isolation ON (the audit's headline gap): default-deny + DNS + the secret store's exclusive egress.
np=$(grep -c "kind: NetworkPolicy" "$OUT" || true)
[ "$np" -ge 9 ] || fail "prod must render the network-isolation layer (>=9 NetworkPolicies), got $np"
grep -q "default-deny" "$OUT" || fail "prod NetworkPolicy set missing default-deny"
grep -q "name: rask-allow-secret-store-egress" "$OUT" || fail "prod NetworkPolicy set missing the egress that admits only the secret store's readers"
# Default-deny egress would leave every store, bus and IdP client unable to reach them ([[XC-202]]): each policy admits
# the peers its value states.
for row in object-store:203.0.113.20/32 bus:198.51.100.30/32 issuer:203.0.113.30/32 postgres:198.51.100.40/32; do
  grep -A40 "name: rask-allow-${row%%:*}-egress$" "$OUT" | grep -q "cidr: ${row#*:}" \
    || fail "prod's NetworkPolicy must admit the ${row%%:*}'s clients to the peers its egress value states (${row#*:})"
done
# NATS isolation (goal cond 8): the general intra-namespace ingress allow must EXCLUDE the nats pods —
# without the exclusion the explicit nats rule is decorative (NetworkPolicies are additive). Then the
# one explicit rule must render: 4222 from the bus's clients, and 6222 between the servers, whose cluster
# routes a three-node bus runs on. The windowed grep pins the ports to THAT rule, not a stray match elsewhere.
grep -qF "values: [openbao, postgres, rustfs, nats, authorization-controller]" "$OUT" \
  || fail "the general intra-namespace ingress allow must exclude the nats pods (with openbao/postgres/rustfs)"
grep -q "name: rask-nats-clients" "$OUT" || fail "prod NetworkPolicy set missing the nats-clients (4222) rule"
for port in 4222 6222; do
  grep -A40 "name: rask-nats-clients" "$OUT" | grep -q "port: $port" \
    || fail "the nats-clients rule must admit port $port"
done

# 2. OpenFGA and its Postgres are the platform's ([[XC-132]]): prod runs neither, and every client dials the endpoints
# the deployer names.
grep -qE "name: rask-(openfga|postgres)$" "$OUT" && fail "prod must not run an OpenFGA or a Postgres (the platform's)"
grep -qE "rask-openfga:8080|@rask-postgres:|image: \"?(postgres|apache/age)" "$OUT" && fail "a prod client dials the in-chart OpenFGA or a development Postgres, or the render runs a database image"
grep -q '"https://fga.example.com"' "$OUT" || fail "prod's FGA clients must dial auth.fgaApiUrl"
# The secret store is the platform's too ([[XC-149]]): prod renders no OpenBao, and its readers read openbao.externalAddr.
grep -qE "^  name: rask-(sa-)?openbao" "$OUT" && fail "prod must not render a secret store (the platform's)"
grep -q 'https://vault.example.com:8200' "$OUT" || fail "prod's secret readers must read openbao.externalAddr"

# 3. The NATS bus is the platform's ([[XC-129]]): prod renders no server, only rask's stream Job against nats.url.
awk '/^kind: StatefulSet$/{f=1} f&&/^  name: /{print $2; f=0}' "$OUT" | grep -qx 'rask-nats' \
  && fail "prod must not render a NATS server (it is a prerequisite)"
grep -q 'S="tls://nats.example.com:4222"' "$OUT" || fail "prod's stream Job must provision rask's streams on the bus nats.url names"

# 4. PodDisruptionBudgets: the request-serving backend (the catalog), the console and the maintenance worker, each run
# at more than one replica. NAMED asserts on the PDB documents themselves, not a count: a raw count is inflated by the subcharts'
# PDBs.
pdb_names=$(awk '/^kind: PodDisruptionBudget$/{f=1} f&&/^  name: /{print $2; f=0}' "$OUT")
for p in catalog console maintenance-worker; do
  grep -qx "rask-$p" <<<"$pdb_names" \
    || fail "prod is missing the rask-$p PodDisruptionBudget (got: $(tr '\n' ' ' <<<"$pdb_names"))"
done

# 5. Anti-affinity: each Deployment a PDB guards spreads across nodes (else one node loss defeats its PDB). Named, by
# the Deployment each spread is rendered in.
spread_names=$(awk '/^kind: /{k=$2} /^  name: /{n=$2} /topologySpreadConstraints:/ && k=="Deployment" {print n}' "$OUT")
for p in catalog console maintenance-worker; do
  grep -qx "rask-$p" <<<"$spread_names" \
    || fail "prod must spread rask-$p across nodes (spread: $(tr '\n' ' ' <<<"$spread_names"))"
done

# 6. Resource tiers: the memory-heavy workload in the release (the catalog's Arrow buffer) gets a limit above the
# chart's own catalog tier (values.yaml `resources.catalog.limits.memory`, the headroom one catalog process needs), sized
# by section 9; the object store is the platform's and outside the release.
to_bytes() { # Gi/Mi → bytes (the only units the chart's memory quantities use)
  case "$1" in
    *Gi) echo $((${1%Gi} * 1024 * 1024 * 1024)) ;;
    *Mi) echo $((${1%Mi} * 1024 * 1024)) ;;
    *) fail "unparseable memory quantity: $1" ;;
  esac
}
# The `catalog:` key of the top-level `resources:` block, and its `limits:` line.
chart_tier=$(awk '/^resources:/{r=1; next} r&&/^[^ #]/{r=0} r&&/^  catalog:/{c=1; next} c&&/^  [^ #]/{c=0}
  c&&/limits:/{if (match($0, /memory: *[0-9]+[MG]i/)) {q=substr($0, RSTART, RLENGTH); sub(/memory: */, "", q); print q; exit}}' "$CHART/values.yaml")
[ -n "$chart_tier" ] || fail "could not read the chart's own catalog tier (resources.catalog.limits.memory) from $CHART/values.yaml"
# The catalog Deployment is the only manifest carrying LANCE_MAX_BODY_BYTES; its limits block follows in
# the same document, so the first memory after the first limits is the catalog's memory limit.
cat_mem=$(awk '/LANCE_MAX_BODY_BYTES/{n=1} n&&/limits:/{l=1} l&&/memory:/{print $2; exit}' "$OUT")
[ -n "$cat_mem" ] || fail "could not extract the catalog memory limit from the render"
[ "$(to_bytes "$cat_mem")" -gt "$(to_bytes "$chart_tier")" ] \
  || fail "prod must tier the memory-heavy workload (the catalog) above the chart's own $chart_tier, got $cat_mem"

# 7. Every service exports to the endpoint the deployer names, and rask ships no Collector, store or alert engine of its
# own (ADR 0153, ADR 0199): the alert rules are deploy/alerting/rules.yml, for the platform's evaluator.
grep -q 'value: "https://otlp.example.com:4318/v1/otlp"' "$OUT" || fail "prod's services must export to observability.export.endpoint"
# Default-deny egress would drop an off-namespace export silently: the exporting services' egress must admit the
# gateway the deployer states (observability.export.egress).
grep -A30 "name: rask-allow-telemetry-export-egress$" "$OUT" | grep -q "cidr: 203.0.113.10/32" \
  || fail "prod's NetworkPolicy must let the services reach the OTLP gateway observability.export.egress names"
grep -qE "name: rask-(vmalert|alertmanager|greptimedb-standalone|perses)$" "$OUT" \
  && fail "prod must not render an observability store, dashboard or alert engine (they are the platform's)"

# 8. NO bespoke scraper is shipped: collecting telemetry is the platform's.
grep -q "name: rask-vmagent$" "$OUT" && fail "vmagent must NOT be shipped (collecting telemetry is the platform's)"

# 8b. THE EDGE'S FORMERLY-UNAUTHENTICATED DOORS STAY SHUT IN PROD.
#
# The telemetry suite (/perses/, /greptime/) is cluster-internal (port-forward only): no rule of the cluster route
# publishes it, and the routes publish /api/* prefixes, the zones and /dex alone (ADR 0165). Assert the doors stay
# CLOSED on the rendered OUTPUT: a route path or an nginx location block reopens a door invisibly.
grep -qE "location /(produce|perses|greptime)" "$OUT" \
  && fail "an nginx location block resurfaced — the nginx gateway is retired (docs/adr/0117-nginx-is-retired-and-the-fastapi-gateway-is-the-in-cluster.md)"
grep -qE 'value: "?/(perses|greptime)' "$OUT" \
  && fail "prod must NOT route /perses or /greptime at the public edge: the telemetry suite is cluster-internal"

# 9. Catalog memory coherence (P1): the load-shed write cap must be sized to the catalog memory tier —
# cap × maxBodyBytes of buffered Arrow-IPC bodies + the chart's own catalog tier as headroom (process + pyarrow decode,
# section 6) must fit the memory limit. The code default (16 × 256MiB = 4Gi) OOM-kills the production tier before
# shedding helps, so prod must ship an explicit, coherent cap (values-prod.yaml states the formula).
# `|| true`: a no-match grep exits 1 and set -e would kill the script BEFORE the actionable fail
# message below — let the emptiness checks do the failing instead.
cap=$(grep -o 'name: LANCE_MAX_CONCURRENT_WRITES, value: "[0-9]*"' "$OUT" | head -1 | grep -o '[0-9]\+' || true)
body=$(grep -o 'name: LANCE_MAX_BODY_BYTES, value: "[0-9]*"' "$OUT" | head -1 | grep -o '[0-9]\+' || true)
[ -n "$cap" ] || fail "prod catalog must set LANCE_MAX_CONCURRENT_WRITES explicitly (else the code default 16 admits 4Gi of buffers)"
[ -n "$body" ] || fail "could not extract LANCE_MAX_BODY_BYTES from the render"
[ "$cap" -ge 1 ] || fail "prod LANCE_MAX_CONCURRENT_WRITES must be >=1 (0 disables shedding → unbounded buffer memory)"
headroom=$(to_bytes "$chart_tier")
peak=$((cap * body + headroom))
[ "$peak" -le "$(to_bytes "$cat_mem")" ] \
  || fail "catalog sizing incoherent: $cap × $body buffered bodies + $chart_tier headroom = $peak bytes > the $cat_mem limit"

# 10. The production overlay names the platform's S3: no in-cluster store DNS anywhere in the render (app env, jobs,
# configs), nothing provisioned on the store with its root, and the endpoint it names reaches the render.
grep -q "rask-rustfs" "$OUT" && fail "a production render dials the development object store"
grep -q "app.kubernetes.io/component: object-store-provisioning" "$OUT" && fail "a production render provisions the store with its root: objectStore.enabled must be false"
grep -q "https://s3.example.com" "$OUT" || fail "the platform's S3 at objectStore.externalEndpoint reaches nothing in the render"

# 11. The prod render takes every credential from the store through ESO: the SecretStore and the
# ExternalSecrets render, no Secret the chart renders carries a credential key, and nothing is generated
# (the Password generator is the dev OpenBao's alone).
grep -q "kind: SecretStore" "$OUT" || fail "prod must render the SecretStore ESO syncs from"
grep -q "kind: Password" "$OUT" && fail "prod must not generate credentials (the Password generator is the dev OpenBao's)"

# 12. Every Job/CronJob POD TEMPLATE carries a component label (the P4 landmine, docs/adr/0124-chart-unification-one-control-plane-each-one-object-store.md, audit 2026-07-24: the
# an unlabeled bucket-provisioning hook matches no object-store ingress client, and every prod install wedges before
# a bucket exists). Pod-template label indents only — 8 spaces (Job) / 12 (CronJob) — so the heredoc'd
# VolumeSnapshot labels inside a command string can't satisfy the check.
# post-delete hooks are exempt: the landmine class is INSTALL-time wedging (an unlabeled hook pod
# that no netpol ingress rule admits), and a post-delete hook cannot wedge an install. Today's only
# such job is the vendored nfd 0.17.3 prune (node-API-only, needs no ingress admission), whose
# labels are hardcoded upstream — revisit if nfd ever grows a prune podLabels hook.
jobs_missing=$(awk '
  /^---/     { if (k && !c && !pd && n != "") print n; k=0; c=0; pd=0; n="" }
  /^kind: Job$/ || /^kind: CronJob$/ { k=1 }
  k && n == "" && /^  name: /        { n=$2 }
  k && /"helm\.sh\/hook": post-delete/ { pd=1 }
  k && (/^        app\.kubernetes\.io\/component:/ || /^            app\.kubernetes\.io\/component:/) { c=1 }
  END        { if (k && !c && !pd && n != "") print n }
' "$OUT")
[ -z "$jobs_missing" ] \
  || fail "Job/CronJob pod templates missing the component label (invisible to component-scoped NetworkPolicies): $(tr '\n' ' ' <<<"$jobs_missing")"

# POD IDENTITY. Asserted on the RENDER: a template that stops naming its SA is invisible to any values
# grep. Every workload's pod names a ServiceAccount, and every name it gives is one this render creates, so no
# pod runs as the namespace's shared `default` and none names an account that does not exist. Measured on this
# overlay 2026-10-15, with the prerequisites outside the release (ADR 0153): 21 workloads naming 12 of the 17
# ServiceAccounts rendered; the other five belong to components the overlay leaves off. The per-pod verdict
# (no idle token, no secret grant to their SAs) is
# tests/chart/test_a_first_party_pod_cannot_read_a_secret_through_the_kube_api.py.
workloads=$(grep -cE '^kind: (Deployment|StatefulSet|DaemonSet|Job|CronJob)$' "$OUT" || true)
named=$(grep -E '^ +serviceAccountName: ' "$OUT" | awk '{print $2}' | tr -d '"' | sort)
named_count=$(grep -c . <<<"$named" || true)
[ "$named_count" -ge "$workloads" ] \
  || fail "prod must give every workload a dedicated ServiceAccount (templates/security-sa.yaml): $workloads workloads, $named_count name one"
rendered=$(awk '/^kind: ServiceAccount$/{sa=1;next} sa && /^  name: /{print $2; sa=0}' "$OUT" | tr -d '"' | sort -u)
unrendered=$(comm -23 <(sort -u <<<"$named") <(echo "$rendered"))
[ -z "$unrendered" ] || fail "workloads name ServiceAccounts this render does not create: $(tr '\n' ' ' <<<"$unrendered")"
sa=$(grep -c "^kind: ServiceAccount" "$OUT" || true)
automount=$(grep -c "automountServiceAccountToken: false" "$OUT" || true)
[ "$automount" -ge 6 ] \
  || fail "prod must stop mounting the SA token into app pods, rendered $automount refusals (>=6 expected; 1 is the baseline)"

# TELEMETRY PROVENANCE. `observability.environment` is the `deployment.environment.name` resource
# attribute on every trace and metric; values.yaml defaults it to `rask` and says "override per deploy",
# which this overlay did not do until 2026-09-16 — so prod telemetry was indistinguishable from dev in
# the same GreptimeDB, and an alert firing on "the estate" could not say which one. Asserted on the
# RENDER, because the attribute is what ships, not the value.
grep -q "deployment.environment.name=prod" "$OUT" \
  || fail "prod telemetry must carry deployment.environment.name=prod (observability.environment) — it renders $(grep -oE 'deployment\.environment\.name=[^,\"]*' "$OUT" | sort -u | head -1)"

echo "✓ prod-render-check: NetworkPolicy=$np, OpenFGA+Postgres+secret store+bus external, PDBs=$(wc -l <<<"$pdb_names") (backends named), spread=$(wc -l <<<"$spread_names") (named), catalog-tier=$cat_mem above $chart_tier, export named, no-bespoke-scraper, write-cap=$cap fits $cat_mem, object-store-externalize atomic, ESO path renders, hook pods labeled, ServiceAccounts=$sa, token-automount-refusals=$automount"
