package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"time"

	"dagger/rask/internal/dagger"
)

const (
	kubeAPIServerImage = "registry.k8s.io/kube-apiserver:v1.37.3"
	etcdImage          = "registry.k8s.io/etcd:3.6.9-0"
	collectorImage     = "otel/opentelemetry-collector-contrib:0.157.0"
	golangciLintImage  = "golangci/golangci-lint:v2.15.0"
)

const (
	// laneKubeIssuer is the API server's address in the operator lane and the `iss` of every ServiceAccount token it
	// signs, which the catalog verifies the operator's token against, as the chart points it at the cluster's issuer.
	laneKubeIssuer = "https://kube:6443"
	// laneOperatorNamespace and the operator's ServiceAccount, `rask-operator` in it, name the account the lane's estate
	// declaration grants `operator`, as the lakehouse chart's `operator.serviceAccount` does.
	laneOperatorNamespace = "rask-operator"
	laneOperatorPrincipal = "kubernetes~system:serviceaccount:" + laneOperatorNamespace + ":rask-operator"
	// laneAuditorPrincipal is the estate admin the lane's test reads the catalog as, so what it finds does not depend on
	// what the operator may see: a person, as the catalog holds every estate administrator to be, signed in at the
	// stack's Dex with the password grant its sign-in client serves.
	laneAuditorPrincipal = laneIDP + "~alice"
	// laneAuditDir is where the lane's collector writes the catalog's exported logs and the test reads them.
	laneAuditDir = "/audit"
)

// laneCollectorConfig keeps the catalog's logs, the audit trail among them, as OTLP JSON lines in a file the test reads,
// and accepts the catalog's spans and metrics so its exports succeed.
const laneCollectorConfig = `receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  file:
    path: ` + laneAuditDir + `/logs.jsonl
  nop: {}
service:
  telemetry:
    logs:
      output_paths: [` + laneAuditDir + `/collector.log]
  pipelines:
    logs: { receivers: [otlp], exporters: [file] }
    traces: { receivers: [otlp], exporters: [nop] }
    metrics: { receivers: [otlp], exporters: [nop] }
`

// OperatorLane proves the rask operator against real collaborators (#891): a real Kubernetes API server and etcd, the
// operator's manager running as its own ServiceAccount under the Role its chart renders, and a real catalog on the
// governed stack (OpenFGA, the object store, the catalog's database) that verifies the operator's token against that
// API server as the cluster's issuer, as the chart's catalog does. The catalog's exported logs reach a collector whose
// file the test reads, so the audit trail is read where a platform reads it.
func (m *Rask) OperatorLane(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	pki, err := newLanePKI()
	if err != nil {
		return "", err
	}
	run := runToken()

	etcd := dag.Container().
		From(etcdImage).
		WithMountedCache("/var/lib/etcd", dag.CacheVolume("rask-operator-etcd-"+run)).
		WithExposedPort(2379).
		WithDefaultArgs([]string{
			"/usr/local/bin/etcd",
			"--data-dir=/var/lib/etcd",
			"--listen-client-urls=http://0.0.0.0:2379",
			"--advertise-client-urls=http://etcd:2379",
		}).
		AsService()
	if etcd, err = etcd.Start(ctx); err != nil {
		return "", fmt.Errorf("starting etcd: %w", err)
	}
	kube := dag.Container().
		From(kubeAPIServerImage).
		WithServiceBinding("etcd", etcd).
		WithDirectory("/pki", pki).
		WithExposedPort(6443).
		WithDefaultArgs([]string{
			"/usr/local/bin/kube-apiserver",
			"--etcd-servers=http://etcd:2379",
			"--secure-port=6443",
			"--tls-cert-file=/pki/kube.crt",
			"--tls-private-key-file=/pki/kube.key",
			"--client-ca-file=/pki/ca.crt",
			"--service-account-issuer=" + laneKubeIssuer,
			// Advertised under the name its serving certificate holds; by default the keys' address is the server's IP.
			"--service-account-jwks-uri=" + laneKubeIssuer + "/openid/v1/jwks",
			"--service-account-key-file=/pki/sa.pub",
			"--service-account-signing-key-file=/pki/sa.key",
			"--service-cluster-ip-range=10.96.0.0/16",
			"--authorization-mode=RBAC",
		}).
		AsService()
	// The API server signs every token of the run with the key it started with, so it stays up from the first token to
	// the last check.
	if kube, err = kube.Start(ctx); err != nil {
		return "", fmt.Errorf("starting the API server: %w", err)
	}

	// The catalog fetches the issuer's discovery and keys with a ServiceAccount token, as the chart's does on a cluster
	// whose issuer serves them only to an authenticated caller.
	fetchToken := dag.Container().
		From(goImage).
		WithServiceBinding("kube", kube).
		WithDirectory("/pki", pki).
		WithExec([]string{"sh", "-ceu", `
curl() { command curl -sS --fail-with-body --cacert /pki/ca.crt --cert /pki/admin.crt --key /pki/admin.key "$@"; }
for i in $(seq 1 90); do curl -o /dev/null https://kube:6443/readyz 2>/dev/null && break; sleep 2; done
curl -o /dev/null https://kube:6443/readyz
curl -o /dev/null -X POST -H 'Content-Type: application/json' https://kube:6443/api/v1/namespaces/default/serviceaccounts \
  -d '{"metadata":{"name":"rask-sa-catalog"}}'
mkdir -p /out
curl -X POST -H 'Content-Type: application/json' \
  https://kube:6443/api/v1/namespaces/default/serviceaccounts/rask-sa-catalog/token \
  -d '{"spec":{"expirationSeconds":14400}}' | sed -n 's/.*"token": *"\([^"]*\)".*/\1/p' > /out/token
test -s /out/token`}).
		File("/out/token")

	stack, err := m.governedStack(ctx, src)
	if err != nil {
		return "", err
	}
	if stack.Dex, err = stack.Dex.Start(ctx); err != nil {
		return "", err
	}
	bus, err := m.laneBus(ctx)
	if err != nil {
		return "", err
	}

	audit := dag.CacheVolume("rask-operator-audit-" + run)
	collector, err := dag.Container().
		From(collectorImage).
		WithNewFile("/etc/otelcol/lane.yaml", laneCollectorConfig).
		WithMountedCache(laneAuditDir, audit, dagger.ContainerWithMountedCacheOpts{Owner: "10001"}).
		WithExposedPort(4318).
		WithDefaultArgs([]string{"/otelcol-contrib", "--config=/etc/otelcol/lane.yaml"}).
		AsService().
		Start(ctx)
	if err != nil {
		return "", fmt.Errorf("starting the collector: %w", err)
	}

	declaration, err := json.Marshal(map[string]any{
		// A project and warehouse the estate declares, which no resource does: a team's resource naming the warehouse's id
		// in a project of its own must leave it as it stands.
		"projects":   []any{map[string]any{"id": "lane-declared", "admins": []any{laneAuditorPrincipal}}},
		"warehouses": []any{map[string]any{"id": "lane-declared-wh", "project": "lane-declared"}},
		"grants":     []any{},
		"estate": map[string]any{
			"admins": []any{laneAuditorPrincipal},
			"roles":  []any{map[string]string{"relation": "operator", "principal": laneOperatorPrincipal}},
		},
	})
	if err != nil {
		return "", err
	}

	catalog := m.catalogContainer(src, stack, bus).
		WithServiceBinding("kube", kube).
		WithFile("/var/run/secrets/rask/sa-fetch/ca.crt", pki.File("ca.crt")).
		WithFile("/var/run/secrets/rask/sa-fetch/token", fetchToken).
		WithEnvVariable("RASK_SA_ISSUER", laneKubeIssuer).
		WithEnvVariable("RASK_SA_AUDIENCE", "rask-catalog").
		WithEnvVariable("RASK_SA_FETCH_TOKEN_FILE", "/var/run/secrets/rask/sa-fetch/token").
		WithEnvVariable("RASK_SA_CA_FILE", "/var/run/secrets/rask/sa-fetch/ca.crt").
		// The estate declaration the lakehouse chart renders with `operator.enabled`, which the catalog converges.
		WithNewFile("/etc/rask/declaration/declaration.json", string(declaration)).
		WithEnvVariable("LANCE_DECLARATION_FILE", "/etc/rask/declaration/declaration.json").
		WithEnvVariable("LANCE_DECLARATION_CONVERGE_PERIOD_SECONDS", "5").
		// Control events announced as the chart's default `catalog.controlEmit` announces them, so a grant the operator
		// makes is read at the events door as a door's grant is.
		WithEnvVariable("LANCE_CONTROL_EMIT_ENABLED", "true").
		// The audit trail exported as the chart's lance.otelEnv exports it.
		WithServiceBinding("collector", collector).
		WithNewFile("/var/run/secrets/rask/otlp/token", "lane").
		WithEnvVariable("RASK_AUDIT_ENABLED", "true").
		WithEnvVariable("OTEL_SERVICE_NAME", "catalog").
		WithEnvVariable("OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER", "rask_service_account").
		WithEnvVariable("RASK_OTLP_TOKEN_FILE", "/var/run/secrets/rask/otlp/token").
		WithEnvVariable("OTEL_TRACES_EXPORTER", "otlp").
		WithEnvVariable("OTEL_METRICS_EXPORTER", "otlp").
		WithEnvVariable("OTEL_LOGS_EXPORTER", "otlp").
		WithEnvVariable("OTEL_METRIC_EXPORT_INTERVAL", "5000").
		WithEnvVariable("OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED", "true").
		// Its output is kept beside the collector's file, so a failed run shows what the catalog said.
		WithMountedCache(laneAuditDir, audit, dagger.ContainerWithMountedCacheOpts{Owner: "10001"}).
		// The engine sets its own OTLP endpoints in every exec for its own telemetry, over any the container declares, so
		// the catalog's start clears them and names the collector itself; otherwise the trail goes to the engine.
		WithDefaultArgs([]string{"sh", "-c", "unset $(env | sed -n 's/^\\(OTEL_EXPORTER_OTLP_[A-Z_]*\\)=.*/\\1/p'); " +
			"export OTEL_EXPORTER_OTLP_ENDPOINT=http://collector:4318 OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf; " +
			"exec opentelemetry-instrument uvicorn catalog.main:app --host 0.0.0.0 --port 2333 > " + laneAuditDir + "/catalog.log 2>&1"}).
		AsService()

	return dag.Container().
		From(goImage).
		WithMountedCache("/go/pkg/mod", dag.CacheVolume("rask-operator-gomod")).
		WithMountedCache("/root/.cache/go-build", dag.CacheVolume("rask-operator-gobuild")).
		WithDirectory("/src", src.Directory("operator")).
		WithWorkdir("/src").
		WithDirectory("/pki", pki).
		WithServiceBinding("kube", kube).
		WithServiceBinding("catalog", catalog).
		WithServiceBinding("dex", stack.Dex).
		WithEnvVariable("LANE_DEX_URL", "http://dex:5556/dex").
		// The development Dex's sign-in client secret (.docker/dex.config.yaml), a fixture value the governance suite uses too.
		WithSecretVariable("LANE_DEX_CLIENT_SECRET", dag.SetSecret("lane-dex-client-secret", "lance-catalog-secret")).
		WithMountedCache(laneAuditDir, audit, dagger.ContainerWithMountedCacheOpts{Owner: "10001"}).
		WithEnvVariable("LANE_KUBE_URL", laneKubeIssuer).
		WithEnvVariable("LANE_PKI", "/pki").
		WithEnvVariable("LANE_CATALOG_URL", "http://catalog:2333").
		WithEnvVariable("LANE_AUDIT_FILE", laneAuditDir+"/logs.jsonl").
		WithEnvVariable("LANE_OPERATOR_NAMESPACE", laneOperatorNamespace).
		WithEnvVariable("LANE_OPERATOR_PRINCIPAL", laneOperatorPrincipal).
		// A failed run prints what reached the collector, and what the catalog and the collector logged at WARNING and above:
		// the one account of a refusal the catalog answered 5xx, or of an export that never arrived.
		WithExec([]string{"sh", "-cu", `
go test -tags lane -count=1 -timeout 20m -v ./test/lane/... && exit 0
rc=$?
echo "== the collector's file: $(wc -c < "$LANE_AUDIT_FILE" 2>/dev/null || echo absent) bytes; its scopes and audit actions =="
grep -o '"scope":{"name":"[^"]*"' "$LANE_AUDIT_FILE" | sort | uniq -c
grep -o '"key":"audit.action","value":{"stringValue":"[^"]*"' "$LANE_AUDIT_FILE" | sort | uniq -c
echo "== the catalog's own warnings and errors, by count =="
grep -E " (WARNING|ERROR|CRITICAL) " "$(dirname "$LANE_AUDIT_FILE")/catalog.log" | cut -c25- | sort | uniq -c | sort -rn | head -40
echo "== the collector's own log =="
grep -v '"info"\|\tinfo\t' "$(dirname "$LANE_AUDIT_FILE")/collector.log" | head -20
exit $rc`}).
		Stdout(ctx)
}

// newLanePKI is one run's cluster trust: a CA, the API server's serving pair for the name `kube`, a client pair in
// `system:masters` for the lane's own setup, and the ServiceAccount signing pair.
func newLanePKI() (*dagger.Directory, error) {
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	caTemplate := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "rask-operator-lane-ca"},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageDigitalSignature,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTemplate, caTemplate, &caKey.PublicKey, caKey)
	if err != nil {
		return nil, err
	}
	ca, err := x509.ParseCertificate(caDER)
	if err != nil {
		return nil, err
	}
	issue := func(serial int64, subject pkix.Name, usage x509.ExtKeyUsage, names []string) ([]byte, []byte, error) {
		key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
		if err != nil {
			return nil, nil, err
		}
		der, err := x509.CreateCertificate(rand.Reader, &x509.Certificate{
			SerialNumber: big.NewInt(serial),
			Subject:      subject,
			NotBefore:    time.Now().Add(-time.Hour),
			NotAfter:     time.Now().Add(24 * time.Hour),
			KeyUsage:     x509.KeyUsageDigitalSignature,
			ExtKeyUsage:  []x509.ExtKeyUsage{usage},
			DNSNames:     names,
			IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
		}, ca, &key.PublicKey, caKey)
		if err != nil {
			return nil, nil, err
		}
		keyPEM, err := privatePEM(key)
		if err != nil {
			return nil, nil, err
		}
		return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), keyPEM, nil
	}
	kubeCert, kubeKey, err := issue(2, pkix.Name{CommonName: "kube"}, x509.ExtKeyUsageServerAuth, []string{"kube", "localhost"})
	if err != nil {
		return nil, err
	}
	adminCert, adminKey, err := issue(3, pkix.Name{CommonName: "lane-admin", Organization: []string{"system:masters"}},
		x509.ExtKeyUsageClientAuth, nil)
	if err != nil {
		return nil, err
	}
	saKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	saKeyPEM, err := privatePEM(saKey)
	if err != nil {
		return nil, err
	}
	saPub, err := x509.MarshalPKIXPublicKey(&saKey.PublicKey)
	if err != nil {
		return nil, err
	}
	return dag.Directory().
		WithNewFile("ca.crt", string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: caDER}))).
		WithNewFile("kube.crt", string(kubeCert)).
		WithNewFile("kube.key", string(kubeKey)).
		WithNewFile("admin.crt", string(adminCert)).
		WithNewFile("admin.key", string(adminKey)).
		WithNewFile("sa.key", string(saKeyPEM)).
		WithNewFile("sa.pub", string(pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: saPub}))), nil
}

func privatePEM(key *ecdsa.PrivateKey) ([]byte, error) {
	der, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		return nil, err
	}
	return pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: der}), nil
}

// OperatorCheck is the operator's gate (make check, CI): everything `go generate` writes is current (the catalog client
// from docs/catalog-openapi.json, the deep copies, the resource definitions and the Role from the code's markers), then
// gofmt, vet and the module's tests, then golangci-lint, the lane's build tag included.
func (m *Rask) OperatorCheck(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	tree := dag.Directory().
		WithDirectory("operator", src.Directory("operator")).
		WithFile("docs/catalog-openapi.json", src.File("docs/catalog-openapi.json"))
	gocache := func(c *dagger.Container) *dagger.Container {
		return c.
			WithMountedCache("/go/pkg/mod", dag.CacheVolume("rask-operator-gomod")).
			WithMountedCache("/root/.cache/go-build", dag.CacheVolume("rask-operator-gobuild"))
	}
	checked, err := dag.Container().
		From(goImage).
		With(gocache).
		WithDirectory("/src", tree).
		WithWorkdir("/src/operator").
		WithExec([]string{"sh", "-ceu", `
cp -r /src/operator /tmp/committed
go generate ./...
if ! diff -r /tmp/committed /src/operator; then echo "go generate changed the files above: run it in operator/ and commit"; exit 1; fi
out=$(gofmt -l .); if [ -n "$out" ]; then echo "gofmt: these files are not formatted:"; echo "$out"; exit 1; fi
go vet ./...
go vet -tags lane ./...
go test -race ./...
echo "generated, formatted, vetted and tested"`}).
		Stdout(ctx)
	if err != nil {
		return "", err
	}
	linted, err := dag.Container().
		From(golangciLintImage).
		With(gocache).
		WithMountedCache("/root/.cache/golangci-lint", dag.CacheVolume("rask-operator-golangci")).
		WithDirectory("/src", tree).
		WithWorkdir("/src/operator").
		WithExec([]string{"golangci-lint", "run", "--build-tags", "lane", "./..."}).
		Stdout(ctx)
	if err != nil {
		return "", err
	}
	return checked + linted, nil
}

// OperatorFixed is the operator gate's write half: golangci-lint's own fixes and formatters applied to operator/, which
// `dagger call operator-fixed export --path=operator` writes back. What it cannot fix, the gate still reports.
func (m *Rask) OperatorFixed(
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) *dagger.Directory {
	return dag.Container().
		From(golangciLintImage).
		WithMountedCache("/go/pkg/mod", dag.CacheVolume("rask-operator-gomod")).
		WithMountedCache("/root/.cache/go-build", dag.CacheVolume("rask-operator-gobuild")).
		WithMountedCache("/root/.cache/golangci-lint", dag.CacheVolume("rask-operator-golangci")).
		WithDirectory("/src/operator", src.Directory("operator")).
		// go generate builds the catalog's client from the document the catalog publishes.
		WithFile("/src/docs/catalog-openapi.json", src.File("docs/catalog-openapi.json")).
		WithWorkdir("/src/operator").
		WithExec([]string{"sh", "-c", "golangci-lint fmt ./... && golangci-lint run --build-tags lane --fix ./... >/dev/null; golangci-lint fmt ./... && go generate ./..."}).
		Directory("/src/operator")
}
