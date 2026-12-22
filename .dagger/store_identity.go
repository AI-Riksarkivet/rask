package main

import (
	"context"

	"dagger/rask/internal/dagger"
)

// A lane's catalog holds no store key (ADR 0170): it exchanges a ServiceAccount token at the store's STS for a session
// under the canned policy the chart grants it. A lane has no Kubernetes to project that token, so
// `scripts/lane_store_issuer.py` stands in for the cluster's issuer.

// laneIssuerURL is where the store reaches the stand-in issuer. RustFS refuses a private address unless its exact origin
// is allowed (`RUSTFS_OUTBOUND_ALLOW_ORIGINS`), and every address in a lane is private.
const laneIssuerURL = "http://issuer:8080"

// laneIssuer is the `iss` of the tokens, which the store must name as its provider's issuer.
const laneIssuer = "https://kubernetes.default.svc.cluster.local"

// laneCatalogSubject is the catalog ServiceAccount's subject in release `rask`, namespace `default`, and the name of the
// canned policy the store grants it.
const laneCatalogSubject = "system:serviceaccount:default:rask-sa-catalog"

// laneStoreAudience is the audience the chart projects a workload's store token for (`objectStore.identity.audience`).
const laneStoreAudience = "rask-object-store"

// laneTokenSeconds outlives every lane's run: the catalog exchanges the same file again during the run, and nothing
// rotates it.
const laneTokenSeconds = "14400"

// laneIdentity is one run's stand-in issuer and the catalog's token it signed.
type laneIdentity struct {
	Issuer       *dagger.Service
	CatalogToken *dagger.File
}

func (m *Rask) laneIdentity(src *dagger.Directory) laneIdentity {
	issuer := []string{"uv", "run", "--no-sync", "python", "scripts/lane_store_issuer.py"}
	keys := m.base(src).WithExec(append(issuer, "key", "/state")).Directory("/state")
	return laneIdentity{
		Issuer: m.base(src).
			WithDirectory("/state", keys).
			WithExposedPort(8080).
			WithDefaultArgs(append(issuer, "serve", "8080", laneIssuerURL, laneIssuer, "/state")).
			AsService(),
		CatalogToken: m.base(src).
			WithDirectory("/state", keys).
			WithExec(append(issuer, "mint", "/state", laneIssuer, laneCatalogSubject, laneStoreAudience, laneTokenSeconds, "/out/token")).
			File("/out/token"),
	}
}

// trustingLaneIssuer configures a RustFS container as deploy/fixtures/rustfs configures the dev store: the issuer as a
// workload provider, the policy chosen by the token's subject.
func trustingLaneIssuer(store *dagger.Container, issuer *dagger.Service) *dagger.Container {
	return store.
		WithServiceBinding("issuer", issuer).
		WithEnvVariable("RUSTFS_IDENTITY_OPENID_CONFIG_URL", laneIssuerURL+"/.well-known/openid-configuration").
		WithEnvVariable("RUSTFS_IDENTITY_OPENID_ISSUER", laneIssuer).
		WithEnvVariable("RUSTFS_IDENTITY_OPENID_CLIENT_ID", laneStoreAudience).
		WithEnvVariable("RUSTFS_IDENTITY_OPENID_CLAIM_NAME", "sub").
		WithEnvVariable("RUSTFS_IDENTITY_OPENID_HIDE_FROM_UI", "true").
		WithEnvVariable("RUSTFS_OUTBOUND_ALLOW_ORIGINS", laneIssuerURL)
}

// provisionLaneStore makes the catalog's bucket and grants the catalog's identity the canned policy the chart renders for
// it, with scripts/rustfs_admin.py, which the provisioning hook runs too.
func (m *Rask) provisionLaneStore(ctx context.Context, src *dagger.Directory, store *dagger.Service, host string) error {
	render := `RELEASE=rask . scripts/stack_values.sh && helm template rask ./chart "${HELM_SET[@]}"` +
		" --api-versions external-secrets.io/v1/ExternalSecret --api-versions generators.external-secrets.io/v1alpha1/Password" +
		" --api-versions generators.external-secrets.io/v1alpha1/VaultDynamicSecret" +
		" --show-only templates/object-store-identities.yaml"
	_, err := withRenderableChart(m.base(src)).
		WithServiceBinding(host, store).
		WithMountedSecret("/run/secrets/rustfs/secret_key", dag.SetSecret("lane-store-root-secret", "rustfsadmin")).
		WithExec([]string{"bash", "-ceu", render + " | uv run --no-sync python scripts/lane_store_issuer.py policy catalog > /tmp/policy.json\n" +
			"uv run --no-sync python scripts/rustfs_admin.py --endpoint http://" + host + ":9000 --root-access-key rustfsadmin" +
			" --root-secret-file /run/secrets/rustfs/secret_key --bucket lance-catalog" +
			` --policy "` + laneCatalogSubject + `=$(cat /tmp/policy.json)"`}).
		Sync(ctx)
	return err
}

// withLaneStoreSession has a catalog container exchange `token` for its session at the store `host`.
func withLaneStoreSession(catalog *dagger.Container, token *dagger.File, host string) *dagger.Container {
	const path = "/var/run/secrets/rask/identity/" + laneStoreAudience + "/token"
	return catalog.
		WithMountedFile(path, token).
		WithEnvVariable("LANCE_S3_WEB_IDENTITY_TOKEN_FILE", path).
		WithEnvVariable("LANCE_S3_STS_ENDPOINT", "http://"+host+":9000")
}
