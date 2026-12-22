#!/usr/bin/env bash
# Render the production overlay (values-prod.yaml) and check what it must hold for security and availability. It needs helm
# and the vendored chart/charts/*.tgz. Run it with `make prod-render-check`.
set -euo pipefail

CHART="${CHART:-chart}"
PROD_VALUES="${PROD_VALUES:-deploy/values-prod.yaml}"

# What values-prod.yaml leaves for the deployer to name, and the chart refuses to render without. A render has no cluster
# to ask, so the operators' APIs are named too.
COMMON=(--api-versions external-secrets.io/v1/ExternalSecret
        --api-versions generators.external-secrets.io/v1alpha1/VaultDynamicSecret
        --set auth.oidc.issuer=https://auth.example.com/dex
        --set auth.oidc.idpId=corp
        --set-json 'auth.oidc.connectors={"ldap":"corp"}'
        --set-string auth.bootstrapAdmin=corp~estate-admin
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

# RENDER_ONLY=PATH writes the render to PATH and checks nothing. `dagger call scan-config` scans it.
if [ -n "${RENDER_ONLY:-}" ]; then cp "$OUT" "$RENDER_ONLY"; exit 0; fi

fail() { echo "!! prod-render-check: $*" >&2; exit 1; }

# 1. Network isolation.
np=$(grep -c "kind: NetworkPolicy" "$OUT" || true)
[ "$np" -ge 9 ] || fail "prod must render the network-isolation layer (>=9 NetworkPolicies), got $np"
grep -q "default-deny" "$OUT" || fail "prod NetworkPolicy set missing default-deny"
grep -q "name: rask-allow-secret-store-egress" "$OUT" || fail "prod NetworkPolicy set missing the egress that admits only the secret store's readers"
# Egress is denied by default, so each of these needs a policy that admits the peers its value names.
for row in object-store:203.0.113.20/32 bus:198.51.100.30/32 issuer:203.0.113.30/32 postgres:198.51.100.40/32; do
  grep -A40 "name: rask-allow-${row%%:*}-egress$" "$OUT" | grep -q "cidr: ${row#*:}" \
    || fail "prod's NetworkPolicy must admit the ${row%%:*}'s clients to the peers its egress value states (${row#*:})"
done
# NetworkPolicies add up, so the general ingress rule must leave the nats pods out, or their own rule limits nothing. That
# rule admits 4222 from the bus's clients and 6222 between its servers.
grep -qF "values: [openbao, postgres, rustfs, nats, authorization-controller]" "$OUT" \
  || fail "the general intra-namespace ingress allow must exclude the nats pods (with openbao/postgres/rustfs)"
grep -q "name: rask-nats-clients" "$OUT" || fail "prod NetworkPolicy set missing the nats-clients (4222) rule"
for port in 4222 6222; do
  grep -A40 "name: rask-nats-clients" "$OUT" | grep -q "port: $port" \
    || fail "the nats-clients rule must admit port $port"
done

# 2. OpenFGA, Postgres and the secret store are the platform's, at the addresses the deployer names.
grep -qE "name: rask-(openfga|postgres)$" "$OUT" && fail "prod must not run an OpenFGA or a Postgres (the platform's)"
grep -qE "rask-openfga:8080|@rask-postgres:|image: \"?(postgres|apache/age)" "$OUT" && fail "a prod client dials the in-chart OpenFGA or a development Postgres, or the render runs a database image"
grep -q '"https://fga.example.com"' "$OUT" || fail "prod's FGA clients must dial auth.fgaApiUrl"
grep -qE "^  name: rask-(sa-)?openbao" "$OUT" && fail "prod must not render a secret store (the platform's)"
grep -q 'https://vault.example.com:8200' "$OUT" || fail "prod's secret readers must read openbao.externalAddr"

# 3. The NATS bus is the platform's. rask renders only the Job that declares its streams on it.
awk '/^kind: StatefulSet$/{f=1} f&&/^  name: /{print $2; f=0}' "$OUT" | grep -qx 'rask-nats' \
  && fail "prod must not render a NATS server (it is a prerequisite)"
grep -q 'S="tls://nats.example.com:4222"' "$OUT" || fail "prod's stream Job must provision rask's streams on the bus nats.url names"

# 4. PodDisruptionBudgets, checked by name because a subchart may render its own.
pdb_names=$(awk '/^kind: PodDisruptionBudget$/{f=1} f&&/^  name: /{print $2; f=0}' "$OUT")
for p in catalog console maintenance-worker; do
  grep -qx "rask-$p" <<<"$pdb_names" \
    || fail "prod is missing the rask-$p PodDisruptionBudget (got: $(tr '\n' ' ' <<<"$pdb_names"))"
done

# 5. Each Deployment with a budget spreads across nodes, or losing one node could take all its pods.
spread_names=$(awk '/^kind: /{k=$2} /^  name: /{n=$2} /topologySpreadConstraints:/ && k=="Deployment" {print n}' "$OUT")
for p in catalog console maintenance-worker; do
  grep -qx "rask-$p" <<<"$spread_names" \
    || fail "prod must spread rask-$p across nodes (spread: $(tr '\n' ' ' <<<"$spread_names"))"
done

# 6. The catalog buffers Arrow bodies, so its memory limit must be above the chart's default for it (values.yaml
# `resources.catalog.limits.memory`), which is what one process needs. Section 9 checks the size.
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
# Only the catalog's Deployment sets LANCE_MAX_BODY_BYTES, and its limits follow in the same document.
cat_mem=$(awk '/LANCE_MAX_BODY_BYTES/{n=1} n&&/limits:/{l=1} l&&/memory:/{print $2; exit}' "$OUT")
[ -n "$cat_mem" ] || fail "could not extract the catalog memory limit from the render"
[ "$(to_bytes "$cat_mem")" -gt "$(to_bytes "$chart_tier")" ] \
  || fail "prod must tier the memory-heavy workload (the catalog) above the chart's own $chart_tier, got $cat_mem"

# 7. Telemetry goes to the endpoint the deployer names, and the release holds no telemetry store, dashboard or alert
# engine.
grep -q 'value: "https://otlp.example.com:4318/v1/otlp"' "$OUT" || fail "prod's services must export to observability.export.endpoint"
# Without this rule the default denial of egress would drop every export silently.
grep -A30 "name: rask-allow-telemetry-export-egress$" "$OUT" | grep -q "cidr: 203.0.113.10/32" \
  || fail "prod's NetworkPolicy must let the services reach the OTLP gateway observability.export.egress names"
grep -qE "name: rask-(vmalert|alertmanager|greptimedb-standalone|perses)$" "$OUT" \
  && fail "prod must not render an observability store, dashboard or alert engine (they are the platform's)"

# 8. No scraper, and no public route to a telemetry dashboard or store.
grep -q "name: rask-vmagent$" "$OUT" && fail "vmagent must NOT be shipped (collecting telemetry is the platform's)"

grep -qE 'value: "?/(perses|greptime)' "$OUT" \
  && fail "prod must NOT route /perses or /greptime at the public edge: the telemetry suite is cluster-internal"

# 9. The writes the catalog admits at once, each with a full body buffered, plus the process itself (the chart's default
# limit) must fit its memory limit. The code's default cap (16 writes of 256 MiB, 4 GiB) does not.
# `|| true`, so a missing value reaches the messages below instead of ending the script.
cap=$(grep -o 'name: LANCE_MAX_CONCURRENT_WRITES, value: "[0-9]*"' "$OUT" | head -1 | grep -o '[0-9]\+' || true)
body=$(grep -o 'name: LANCE_MAX_BODY_BYTES, value: "[0-9]*"' "$OUT" | head -1 | grep -o '[0-9]\+' || true)
[ -n "$cap" ] || fail "prod catalog must set LANCE_MAX_CONCURRENT_WRITES explicitly (else the code default 16 admits 4Gi of buffers)"
[ -n "$body" ] || fail "could not extract LANCE_MAX_BODY_BYTES from the render"
[ "$cap" -ge 1 ] || fail "prod LANCE_MAX_CONCURRENT_WRITES must be >=1 (0 disables shedding → unbounded buffer memory)"
headroom=$(to_bytes "$chart_tier")
peak=$((cap * body + headroom))
[ "$peak" -le "$(to_bytes "$cat_mem")" ] \
  || fail "catalog sizing incoherent: $cap × $body buffered bodies + $chart_tier headroom = $peak bytes > the $cat_mem limit"

# 10. The object store is the platform's, and nothing here provisions it with its root pair.
grep -q "rask-rustfs" "$OUT" && fail "a production render dials the development object store"
grep -q "app.kubernetes.io/component: object-store-provisioning" "$OUT" && fail "a production render provisions the store with its root: objectStore.enabled must be false"
grep -q "https://s3.example.com" "$OUT" || fail "the platform's S3 at objectStore.externalEndpoint reaches nothing in the render"

# 11. Credentials come from the secret store, and none is generated.
grep -q "kind: SecretStore" "$OUT" || fail "prod must render the SecretStore ESO syncs from"
grep -q "kind: Password" "$OUT" && fail "prod must not generate credentials (the Password generator is the dev OpenBao's)"

# 12. Every Job's pod template carries the component label. The NetworkPolicies admit pods by it, so an install would hang
# on a hook pod without one. A post-delete hook cannot hang an install and is exempt. The label is matched at a pod
# template's indent, 8 spaces in a Job and 12 in a CronJob, so text inside a command does not count.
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

# 13. Every workload names a ServiceAccount this render creates, so no pod runs as the namespace's `default`.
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

# 14. Telemetry names its environment, or production's cannot be told from development's in one backend.
grep -q "deployment.environment.name=prod" "$OUT" \
  || fail "prod telemetry must carry deployment.environment.name=prod (observability.environment) — it renders $(grep -oE 'deployment\.environment\.name=[^,\"]*' "$OUT" | sort -u | head -1)"

echo "✓ prod-render-check: NetworkPolicy=$np, OpenFGA+Postgres+secret store+bus external, PDBs=$(wc -l <<<"$pdb_names") (backends named), spread=$(wc -l <<<"$spread_names") (named), catalog-tier=$cat_mem above $chart_tier, export named, no-bespoke-scraper, write-cap=$cap fits $cat_mem, object-store-externalize atomic, ESO path renders, hook pods labeled, ServiceAccounts=$sa, token-automount-refusals=$automount"
