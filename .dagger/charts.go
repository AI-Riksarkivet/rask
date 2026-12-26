package main

import (
	"context"
	"fmt"

	"dagger/rask/internal/dagger"
)

// chartsBaseImage is Debian because scripts/prod_render_check.sh needs GNU grep, awk and bash, not busybox.
const chartsBaseImage = "debian:trixie-slim"

// greptimeImage is the GreptimeDB the observability fixture runs (deploy/fixtures/observability). Move both together:
// the alert drill checks the rules against this engine.
const greptimeImage = "docker.io/greptime/greptimedb:v1.1.1"

// helmVersion is also the helm scripts/k3s-install.sh puts on a new computer, where `make k3s-up` passes
// --take-ownership: helm has that flag from 3.17.0.
const helmVersion = "3.22.2"

// helmSHA256 is the digest of helmVersion's archive per architecture, from get.helm.sh's `.sha256sum` files.
var helmSHA256 = map[string]string{
	"amd64": "ceb5ab7ba9f8e973a79c23fe68b5932dbf4f943cb2de0679aaf54e68794a9ffd",
	"arm64": "1206981b10ab2ec836a94c9b9041712baf465d58bf89841d57366d4e04c80e7d",
}

// helmDocsVersion must equal the Makefile's HELM_DOCS_V: another version renders another chart/README.md, which the
// staleness check refuses.
const helmDocsVersion = "1.14.2"

// helmDocsSHA256 is the archive's digest per architecture, from the release's `checksums.txt`.
var helmDocsSHA256 = map[string]string{
	"amd64": "a8cf72ada34fad93285ba2a452b38bdc5bd52cc9a571236244ec31022928d6cc",
	"arm64": "c3787212332386dcd122debef7848feb165aa701467ae3e3442df7638f3ac4e4",
}

// helmSchemaVersion is the helm-values-schema-json that writes chart/values.schema.json, and must equal the Makefile's
// HELM_SCHEMA_V.
const helmSchemaVersion = "2.6.0"

// helmSchemaSHA256 is the archive's digest per architecture, from the release's `helm-values-schema-json-checksum.sha`.
var helmSchemaSHA256 = map[string]string{
	"amd64": "c3447c1be91b987678e70996451b6cf2169b9f44fea8fe670dc0f340281f11e8",
	"arm64": "baf7c867fb4cb6903f49e5698b74a850912b6af9c84108668351e312b59e0e4f",
}

const promVersion = "2.55.1"

// promSHA256 is the archive's digest per architecture, from the release's `sha256sums.txt`.
var promSHA256 = map[string]string{
	"amd64": "19700bdd42ec31ee162e4079ebda4cd0a44432df4daa637141bdbea4b1cd8927",
	"arm64": "af43368bc6379c3c8bd5ac0b82208060bba22267bf01ad3ab5df56ad5725bf88",
}

// fetchPinned is the shell that reads the container's architecture into $a, downloads `url` (which may name ${a}) to
// `file` and holds it to the digest `sums` gives that architecture, before anything unpacks or runs it.
func fetchPinned(sums map[string]string, url string, file string) string {
	return "set -eu; a=\"$(dpkg --print-architecture)\"; " +
		"case \"$a\" in amd64) sum=" + sums["amd64"] + ";; arm64) sum=" + sums["arm64"] + ";; *) echo \"no pinned digest for $a\" >&2; exit 1;; esac; " +
		"curl -fsSL -o " + file + " \"" + url + "\"; " +
		"echo \"$sum  " + file + "\" | sha256sum -c --strict -; "
}

// helmBinary is the pinned helm, for the container's own architecture.
func helmBinary() *dagger.File {
	return dag.Container().
		From(chartsBaseImage).
		WithExec([]string{"apt-get", "update"}).
		WithExec([]string{"apt-get", "install", "-y", "--no-install-recommends", "curl", "ca-certificates"}).
		WithExec([]string{"sh", "-c",
			fetchPinned(helmSHA256, "https://get.helm.sh/helm-v"+helmVersion+"-linux-${a}.tar.gz", "/tmp/helm.tgz") +
				"tar xzf /tmp/helm.tgz -C /tmp && install -m0755 /tmp/linux-${a}/helm /usr/local/bin/helm"}).
		File("/usr/local/bin/helm")
}

// chartsBase is the container of the chart gates: make, the pinned helm, promtool, helm-docs and helm-schema, and the
// source without `.localbin`, whose binaries the make targets could otherwise run.
func (m *Rask) chartsBase(src *dagger.Directory) *dagger.Container {
	return dag.Container().
		From(chartsBaseImage).
		WithExec([]string{"apt-get", "update"}).
		WithExec([]string{"apt-get", "install", "-y", "--no-install-recommends", "make", "curl", "ca-certificates"}).
		WithFile("/usr/local/bin/helm", helmBinary()).
		WithExec([]string{"sh", "-c",
			fetchPinned(promSHA256, "https://github.com/prometheus/prometheus/releases/download/v"+promVersion+
				"/prometheus-"+promVersion+".linux-${a}.tar.gz", "/tmp/prometheus.tgz") +
				"tar xzf /tmp/prometheus.tgz -C /tmp && install -m0755 /tmp/prometheus-" + promVersion +
				".linux-${a}/promtool /usr/local/bin/promtool"}).
		// helm-docs names its amd64 archive x86_64.
		WithExec([]string{"sh", "-c",
			fetchPinned(helmDocsSHA256, "https://github.com/norwoodj/helm-docs/releases/download/v"+helmDocsVersion+
				"/helm-docs_"+helmDocsVersion+"_Linux_$(echo $a | sed s/amd64/x86_64/).tar.gz", "/tmp/helm-docs.tgz") +
				"tar xzf /tmp/helm-docs.tgz -C /usr/local/bin helm-docs"}).
		WithExec([]string{"sh", "-c",
			fetchPinned(helmSchemaSHA256, "https://github.com/losisin/helm-values-schema-json/releases/download/v"+helmSchemaVersion+
				"/helm-values-schema-json_"+helmSchemaVersion+"_linux_${a}.tgz", "/tmp/helm-schema.tgz") +
				"tar xzf /tmp/helm-schema.tgz -C /tmp schema && install -m0755 /tmp/schema /usr/local/bin/helm-schema"}).
		WithDirectory("/src", src, dagger.ContainerWithDirectoryOpts{
			Exclude: []string{"**/.env", "**/.env.*", ".venv", ".git", "node_modules", ".dagger", "frontend/node_modules", ".localbin"},
		}).
		WithWorkdir("/src")
}

// Charts runs the chart's gates: helm lint, the renders and what they must hold, the production overlay's render check,
// the alert rules under promtool, and whether the generated chart docs are current. It stops at the first failure.
func (m *Rask) Charts(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	// The helm module's own default image is not pinned.
	lintBase := dag.Container().From(chartsBaseImage).
		WithExec([]string{"apt-get", "update"}).
		WithExec([]string{"apt-get", "install", "-y", "--no-install-recommends", "ca-certificates"}).
		WithFile("/usr/local/bin/helm", helmBinary())
	if _, err := dag.Helm(src.Directory("chart"), dagger.HelmOpts{BaseHelmContainer: lintBase}).Lint(ctx); err != nil {
		return "", fmt.Errorf("helm lint: %w", err)
	}
	return m.chartsBase(src).
		// Git ignores chart/charts/, so a fresh checkout has no subcharts and no render succeeds.
		WithExec([]string{"make", "k3s-deps"}).
		// `helm lint` exits 0 on a chart whose `required` guards refuse every render.
		WithExec([]string{"sh", "-c", "helm template rask chart " + renderArgs + " >/dev/null"}).
		WithExec([]string{"bash", "-c", networkPolicyGate}).
		WithExec([]string{"bash", "-c", securityGate}).
		WithExec([]string{"make", "prod-render-check"}).
		WithExec([]string{"make", "alert-rules-check"}).
		WithExec([]string{"make", "chart-docs-check"}).
		Stdout(ctx)
}

// renderArgs is the least a real deployment must state for the chart to render: each argument answers a guard in
// chart/templates that refuses the render without it. Naming `image.repository` is what makes it a real deployment;
// tests/chart renders with `image.localImages` instead. The addresses are documentation ranges and example.com names.
const renderArgs = "--set image.repository=ghcr.io/example/rask " +
	"--set-string image.tags.lance-rest-catalog=1.2.3 --set-string image.tags.web-console=1.2.3 " +
	"--set-string nats.url=tls://nats.example.com:4222 " +
	"--set route.parentRefs[0].name=edge --set route.parentRefs[0].namespace=edge-system " +
	"--set route.hostnames[0]=lance.example.com " +
	"--set networkPolicy.apiServerEgress[0].to[0].ipBlock.cidr=192.0.2.10/32 " +
	"--set networkPolicy.apiServerEgress[0].ports[0].port=6443 " +
	"--api-versions external-secrets.io/v1/ExternalSecret " +
	"--api-versions generators.external-secrets.io/v1alpha1/VaultDynamicSecret " +
	"--set-string auth.oidc.issuer=https://auth.example.com/dex " +
	"--set-string auth.oidc.idpId=corp " +
	"--set-string auth.oidc.connectors.ldap=corp " +
	"--set-string auth.bootstrapAdmin=corp~estate-admin " +
	"--set openbao.enabled=false " +
	"--set-string openbao.externalAddr=https://vault.example.com:8200 " +
	"--set openbao.egress[0].to[0].ipBlock.cidr=198.51.100.20/32 " +
	"--set openbao.egress[0].ports[0].port=8200 " +
	"--set signing.provisioned=true " +
	"--set nats.auth.provisioned=true " +
	"--set objectStore.events.provisioned=true " +
	"--set objectStore.enabled=false " +
	"--set-string objectStore.externalEndpoint=https://s3.example.com " +
	"--set postgres.enabled=false " +
	"--set-string postgres.externalHost=pg.example.com " +
	"--set postgres.egress[0].to[0].ipBlock.cidr=198.51.100.40/32 " +
	"--set postgres.egress[0].ports[0].port=5432 " +
	"--set-string openfga.podAnnotations.rask\\\\.dev/openfga-datastore=pg.example.com:5432/openfga " +
	"--set objectStore.egress[0].to[0].ipBlock.cidr=203.0.113.20/32 " +
	"--set objectStore.egress[0].ports[0].port=443 " +
	"--set nats.egress[0].to[0].ipBlock.cidr=198.51.100.30/32 " +
	"--set nats.egress[0].ports[0].port=4222 " +
	"--set auth.oidc.egress[0].to[0].ipBlock.cidr=203.0.113.30/32 " +
	"--set auth.oidc.egress[0].ports[0].port=443 " +
	"--set dex.enabled=false"

// networkPolicyGate checks that `networkPolicy.enabled=false` renders no NetworkPolicy and `true` the isolation set.
const networkPolicyGate = `set -euo pipefail
RENDER_ARGS="` + renderArgs + `"
# Comment lines are dropped, so no check below is met, or failed, by a comment.
render() { helm template rask chart $RENDER_ARGS "$@" | grep -v '^[[:space:]]*#'; }
# A render goes to a file first, so that one that fails stops the script: in '$(render | grep -c X || true)' it would count
# as no X. The Deployment shows that something was rendered.
render --set networkPolicy.enabled=false > /tmp/np-off.yaml
grep -q "kind: Deployment" /tmp/np-off.yaml
off=$(grep -c "kind: NetworkPolicy" /tmp/np-off.yaml || true); [ "$off" = "0" ] || exit 1
render --set networkPolicy.enabled=true > /tmp/np.yaml
count=$(grep -c "kind: NetworkPolicy" /tmp/np.yaml); [ "$count" -ge 9 ] || exit 1
grep -q "default-deny" /tmp/np.yaml
grep -q "allow-dns" /tmp/np.yaml
grep -q "k8s-app: kube-dns" /tmp/np.yaml
grep -q -- "-allow-secret-store-egress" /tmp/np.yaml
grep -q "NotIn" /tmp/np.yaml`

// securityGate checks that every workload names a ServiceAccount the chart renders, that a first-party account has no
// token unless a binding uses it, and that no pod runs as a database's uid.
const securityGate = `set -euo pipefail
RENDER_ARGS="` + renderArgs + `"
# Comment lines are dropped, so no check below is met, or failed, by a comment.
render() { helm template rask chart $RENDER_ARGS "$@" | grep -v '^[[:space:]]*#'; }
# To a file first, as in networkPolicyGate: a render that fails stops the script.
render > /tmp/sa.yaml
grep -q "kind: Deployment" /tmp/sa.yaml
# Every workload's pod names a ServiceAccount this render creates, so none runs as the namespace's shared 'default'.
workloads=$(grep -cE '^kind: (Deployment|StatefulSet|DaemonSet|Job|CronJob)$' /tmp/sa.yaml || true)
named=$(grep -E '^ +serviceAccountName: ' /tmp/sa.yaml | awk '{print $2}' | tr -d '"' | sort || true)
[ "$(grep -c . <<<"$named" || true)" -ge "$workloads" ] || exit 1
rendered=$(awk '/^kind: ServiceAccount$/{sa=1;next} sa && /^  name: /{print $2; sa=0}' /tmp/sa.yaml | tr -d '"' | sort -u)
[ -z "$(comm -23 <(sort -u <<<"$named") <(echo "$rendered"))" ] || exit 1
# A first-party account ('-sa-' in its name) has no token unless a binding uses it: a token nothing uses is a credential for
# whoever reads the pod.
tokened=$(awk '/^---/{if(n!="" && !off) print n; n=""; off=0; sa=0} /^kind: ServiceAccount$/{sa=1} sa && /^  name: /{n=$2} sa && /^automountServiceAccountToken: false/{off=1} END{if(n!="" && !off) print n}' /tmp/sa.yaml | tr -d '"' | grep -- '-sa-' | sort -u || true)
bound=$(grep -A1 -E '^ +- kind: ServiceAccount$' /tmp/sa.yaml | awk '/name:/{print $2}' | tr -d '"' | sort -u || true)
[ -z "$(comm -23 <(echo "$tokened") <(echo "$bound"))" ] || exit 1
# 'if', not '!': set -e ignores a negated command, so '! grep -q' could never fail this gate.
if grep -q "runAsUser: 999" /tmp/sa.yaml; then exit 1; fi
grep -q "runAsUser: 65532" /tmp/sa.yaml`

// AlertRulesDrill checks that GreptimeDB accepts the expression of every shipped alert rule. promtool, which
// `make alert-rules-check` runs, accepts expressions GreptimeDB answers with an error, and such a rule never fires. An
// empty store is enough.
//
// It runs the script and not `make alert-rules-drill`, which passes when no datasource answers.
func (m *Rask) AlertRulesDrill(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	greptime := dag.Container().
		From(greptimeImage).
		WithExposedPort(4000).
		// Dagger does not put an image's ENTRYPOINT before a service's default args, so the binary is named.
		WithDefaultArgs([]string{"greptime", "standalone", "start", "--http-addr", "0.0.0.0:4000"}).
		AsService()

	return m.base(src).
		WithServiceBinding("greptimedb", greptime).
		WithEnvVariable("RASK_GREPTIME_URL", "http://greptimedb:4000").
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/alert_rules_drill.py"}).
		Stdout(ctx)
}
