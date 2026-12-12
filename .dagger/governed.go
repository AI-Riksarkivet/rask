package main

import (
	"context"
	"strconv"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

const (
	openfgaImage  = "openfga/openfga:v1.18.3"
	dexImage      = "ghcr.io/dexidp/dex:v2.46.1"
	fgaPostgresIm = "postgres:19-alpine"
)

const (
	// laneConnectors is the catalog's `RASK_OIDC_CONNECTORS` in these lanes ([[LH-063]]): the lane Dex's one connector,
	// its password database `local`, is the idp id `laneIDP`, which also names the lane Dex's clients (`RASK_OIDC_IDP_ID`), as
	// the chart maps the development Dex's.
	laneConnectors = `{"local":"dex"}`
	laneIDP        = "dex"
)

// governedStack is the platform the governance chain's catalog runs on: an object store with the catalog's
// bucket, the catalog's database, OpenFGA on its own Postgres, and Dex.
//
// ORDERING IS EXPLICIT AND EACH STEP EARNED ITS PLACE. Dagger has no "after this one-shot completed"
// condition on a binding, so a one-shot is sequenced by forcing it to evaluate. Two traps this already hit for real, both of
// which surface as somebody else's bug:
//
//   - Dagger services are REFERENCE-COUNTED, and this bit twice. A bootstrap that finishes drops its
//     dependency to zero references, which STOPS it. The bucket created in step one was gone by step
//     three and pylance reported `NoSuchBucket` as if the catalog were broken; then the OpenFGA
//     migration was rolled back the same way and `/healthz` answered 500 as if the server were.
//     Every backing service with state keeps a cache volume for that reason.
//     The tell is that the symptom always names the wrong component.
//   - OpenFGA needs `migrate` before `run`, and skipping it does not fail at startup: the server
//     comes up and the first authorization call fails against absent tables.
type governedStack struct {
	Store   *dagger.Service
	OpenFGA *dagger.Service
	Dex     *dagger.Service
	// Database is the catalog's own database, provisioned and migrated as a release does it.
	Database *catalogDatabase
	// StoreToken is the catalog's ServiceAccount token the store's STS exchanges (`laneIdentity`).
	StoreToken *dagger.File
}

// runToken makes every volume in a run unique to that run.
//
// The volumes are REQUIRED for durability inside a run (a bootstrap that finishes drops its service to
// zero references and stops it), and a NAMED volume shared across runs then leaks the estate: a
// namespace a previous run created is still there, so `create` answers 409 where the test expects 200.
// Worse, the obvious fix — dropping and recreating the bucket in the bootstrap — does nothing, because
// Dagger caches that exec by its inputs and the command string never changes. It ran once, months of
// runs ago in cache terms, and every run since reused the result.
//
// A per-run name gives both properties at once: durable within the run, fresh between runs. The cost
// is re-running the OpenFGA migration each time, which is the correct cost for an e2e — `make dagger-gc`
// reclaims the volumes.
func runToken() string {
	return strconv.FormatInt(time.Now().UnixNano(), 36)
}

func (m *Rask) governedStack(ctx context.Context, src *dagger.Directory) (*governedStack, error) {
	run := runToken()
	identity := m.laneIdentity(src)
	store := trustingLaneIssuer(dag.Container().
		From(rustfsImage).
		WithEnvVariable("RUSTFS_ACCESS_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_SECRET_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_ADDRESS", ":9000").
		WithMountedCache("/data", dag.CacheVolume("rask-governed-store-"+run), dagger.ContainerWithMountedCacheOpts{Owner: rustfsUser}).
		WithExposedPort(9000), identity.Issuer).
		AsService()

	// The catalog's bucket and the catalog's canned policy, as the chart's provisioning hook makes them.
	if err := m.provisionLaneStore(ctx, src, store, "store"); err != nil {
		return nil, err
	}

	const fgaDSN = "postgres://openfga:openfga@fga-postgres:5432/openfga?sslmode=disable"
	fgaPostgres := dag.Container().
		From(fgaPostgresIm).
		WithEnvVariable("POSTGRES_USER", "openfga").
		WithEnvVariable("POSTGRES_PASSWORD", "openfga").
		WithEnvVariable("POSTGRES_DB", "openfga").
		WithEnvVariable("POSTGRES_HOST_AUTH_METHOD", "trust").
		// A VOLUME, for the SAME reason the store has one, and I hit this twice in one sitting after
		// writing the warning above. `migrate` runs, `Sync` forces it to finish — and finishing drops
		// fga-postgres to zero references, so it stops and the migration goes with it. OpenFGA then
		// starts against empty tables and answers `/healthz` with a 500, which reads as "OpenFGA is
		// broken" rather than "its database was rolled back underneath it".
		//
		// Mounted at /var/lib/postgresql, the image's own volume from Postgres 18 on, whose entrypoint keeps its data
		// directory in `<major>/docker` under it and refuses to start with a mount at /var/lib/postgresql/data, which it
		// reads as a volume left from a major before 18 (docker-entrypoint.sh of postgres:19-alpine, read 2026-12-12).
		WithMountedCache("/var/lib/postgresql", dag.CacheVolume("rask-governed-fga-pg-"+run)).
		WithExposedPort(5432).
		WithDefaultArgs([]string{"docker-entrypoint.sh", "postgres"}).
		AsService()

	// Wait for Postgres in a container that HAS a shell. The OpenFGA image is distroless — no `sh`,
	// no `nc` — so the readiness loop cannot live in the migrate step itself (`exec: "sh": executable
	// file not found in $PATH`). The wait is its own step and `Sync` orders it.
	if _, err := dag.Container().
		From(fgaPostgresIm).
		WithServiceBinding("fga-postgres", fgaPostgres).
		WithExec([]string{"sh", "-c", "until pg_isready -h fga-postgres -U openfga; do sleep 1; done"}).
		Sync(ctx); err != nil {
		return nil, err
	}

	// `migrate` BEFORE `run`, and it must finish first — see the type's comment. No shell wrapper:
	// the image has none, so the binary is invoked directly.
	if _, err := dag.Container().
		From(openfgaImage).
		WithServiceBinding("fga-postgres", fgaPostgres).
		WithEnvVariable("OPENFGA_DATASTORE_ENGINE", "postgres").
		WithEnvVariable("OPENFGA_DATASTORE_URI", fgaDSN).
		WithExec([]string{"/openfga", "migrate"}).
		Sync(ctx); err != nil {
		return nil, err
	}

	openfga := dag.Container().
		From(openfgaImage).
		WithServiceBinding("fga-postgres", fgaPostgres).
		WithEnvVariable("OPENFGA_DATASTORE_ENGINE", "postgres").
		WithEnvVariable("OPENFGA_DATASTORE_URI", fgaDSN).
		WithEnvVariable("OPENFGA_LOG_FORMAT", "json").
		WithExposedPort(8080).
		WithDefaultArgs([]string{"/openfga", "run"}).
		AsService()

	dexConfig, err := src.File(".docker/dex.config.yaml").Contents(ctx)
	if err != nil {
		return nil, err
	}
	if !strings.HasSuffix(dexConfig, "\n") {
		dexConfig += "\n"
	}
	dex := dag.Container().
		From(dexImage).
		WithNewFile("/etc/dex/config.yaml", dexConfig).
		WithExposedPort(5556).
		WithDefaultArgs([]string{"dex", "serve", "/etc/dex/config.yaml"}).
		AsService()

	database, err := m.catalogDatabase(ctx, src)
	if err != nil {
		return nil, err
	}

	return &governedStack{Store: store, OpenFGA: openfga, Dex: dex, Database: database, StoreToken: identity.CatalogToken}, nil
}

// The lane's bus keeps the catalog's commit announcements on the LINEAGE stream and its control events on the
// CATALOG_CONTROL stream, as the chart's stream Job declares both on the estate (`chart/templates/nats-stream-job.yaml`),
// so the lane declares them before the catalog starts.
const (
	laneBusURL        = "nats://bus:4222"
	laneBusTokenPath  = "/var/run/rask/bus-token"
	laneLineageStream = `{"name":"LINEAGE","subjects":["lineage.events.>"],"retention":"limits","max_consumers":-1,"max_msgs":-1,"max_bytes":-1,"max_msgs_per_subject":-1,"max_msg_size":-1,"max_age":86400000000000,"storage":"file","discard":"old","num_replicas":1,"duplicate_window":120000000000,"deny_delete":true,"deny_purge":true,"allow_rollup_hdrs":false,"allow_direct":true}`
	laneControlStream = `{"name":"CATALOG_CONTROL","subjects":["catalog.control.>"],"retention":"limits","max_consumers":-1,"max_msgs":-1,"max_bytes":-1,"max_msgs_per_subject":-1,"max_msg_size":-1,"max_age":86400000000000,"storage":"file","discard":"old","num_replicas":1,"duplicate_window":120000000000,"deny_delete":true,"deny_purge":true,"allow_rollup_hdrs":false,"allow_direct":true}`
)

// laneBus is a NATS JetStream server holding the commit topic's and the control topic's streams, started.
//
// IT ADMITS EVERY CONNECTION. Which user may publish or pull what, the token a pod presents and the session the signer
// grants it are the nats-auth lane's claim, on the permission table the chart renders; this lane's claim is that the
// catalog announces what it commits and serves it on its commit feed.
func (m *Rask) laneBus(ctx context.Context) (*dagger.Service, error) {
	bus, err := dag.Container().
		From(natsImage).
		WithExposedPort(4222).
		WithDefaultArgs([]string{"nats-server", "-js"}).
		AsService().
		Start(ctx)
	if err != nil {
		return nil, err
	}
	_, err = dag.Container().
		From(natsBoxImage).
		WithServiceBinding("bus", bus).
		// Every run starts a bus of its own holding no stream, and the declare's inputs are the same on every run, so
		// without a value of this run's the engine answers the declare from its cache and the bus is left without them.
		WithEnvVariable("RASK_LANE_RUN", runToken()).
		WithNewFile("/tmp/stream.json", laneLineageStream).
		WithNewFile("/tmp/control.json", laneControlStream).
		WithExec([]string{"nats", "--server", laneBusURL, "stream", "add", "--config", "/tmp/stream.json"}).
		WithExec([]string{"nats", "--server", laneBusURL, "stream", "add", "--config", "/tmp/control.json"}).
		Sync(ctx)
	if err != nil {
		return nil, err
	}
	return bus, nil
}

// onLaneBus names `ctr` the lane's bus as the chart names a pod its own: the address, the user it connects as, and a
// file holding the token it presents, which this bus does not read.
func onLaneBus(ctr *dagger.Container, bus *dagger.Service, user string) *dagger.Container {
	return ctr.
		WithServiceBinding("bus", bus).
		WithNewFile(laneBusTokenPath, "lane").
		WithEnvVariable("RASK_BUS_URL", laneBusURL).
		WithEnvVariable("RASK_BUS_USER", user).
		WithEnvVariable("RASK_BUS_TOKEN_FILE", laneBusTokenPath)
}

// catalogService builds the REST catalog from its own dockerfile and points it at a governed stack: its database, OIDC
// against the stack's Dex, OpenFGA enforced, and every committed write announced on `bus`.
//
// THE EMISSION IS ON, as the chart renders it (`LANCE_LINEAGE_EMIT_ENABLED`). Without it the catalog runs perfectly and
// simply announces nothing, so the provenance assertions fail against a healthy service: the emit is the thing under
// test, not a side effect of it.
func (m *Rask) catalogService(src *dagger.Directory, stack *governedStack, bus *dagger.Service) *dagger.Service {
	return m.catalogContainer(src, stack, bus).AsService()
}

// catalogContainer is catalogService's container before it starts, for a lane that configures the catalog further.
func (m *Rask) catalogContainer(src *dagger.Directory, stack *governedStack, bus *dagger.Service) *dagger.Container {
	return withLaneStoreSession(stack.Database.attach(onLaneBus(m.Image(src, "rest-catalog", "", "", "", nil, ""), bus, "catalog")).
		WithServiceBinding("store", stack.Store), stack.StoreToken, "store").
		WithEnvVariable("LANCE_REST_IMPL", "dir").
		WithEnvVariable("LANCE_REST_ROOT", "s3://lance-catalog").
		WithEnvVariable("LANCE_S3_ENDPOINT", "http://store:9000").
		WithEnvVariable("LANCE_S3_REGION", "us-east-1").
		WithEnvVariable("LANCE_S3_ALLOW_HTTP", "true").
		WithEnvVariable("LANCE_S3_VIRTUAL_HOSTED", "false").
		WithServiceBinding("dex", stack.Dex).
		WithServiceBinding("openfga", stack.OpenFGA).
		WithEnvVariable("RASK_OIDC_ENABLED", "true").
		WithEnvVariable("RASK_OIDC_ISSUER", "http://dex:5556/dex").
		WithEnvVariable("RASK_OIDC_AUDIENCE", "rask-lakehouse").
		WithEnvVariable("RASK_OIDC_IDP_ID", laneIDP).
		WithEnvVariable("RASK_OIDC_CONNECTORS", laneConnectors).
		// Dex serves discovery over http here. Dev only — the chart never sets this.
		WithEnvVariable("RASK_OIDC_ALLOW_INSECURE", "true").
		WithEnvVariable("RASK_FGA_ENABLED", "true").
		WithEnvVariable("RASK_FGA_API_URL", "http://openfga:8080").
		WithEnvVariable("LANCE_LINEAGE_EMIT_ENABLED", "true").
		WithExposedPort(2333)
}

// GovernanceChain proves the dataops loop end to end: authorization, provenance AUTHORSHIP, and
// derivation lineage — with real Dex id_tokens and not one hand-written tuple.
//
// Everything it needs beyond the governed stack is a bus the catalog announces its commits on: the authorship and the
// derivation are the catalog's own record, read at its commit feed and its upstream and downstream doors.
//
// The catalog runs with emission ON, as the chart renders it (`catalogService`): authorization alone passes with
// emission off, so a run without it would prove the authz half and skip the provenance half.
func (m *Rask) GovernanceChain(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// Run the narrated demo instead of the assertions (the retired script's DEMO=1).
	// +optional
	demo bool,
) (string, error) {
	stack, err := m.governedStack(ctx, src)
	if err != nil {
		return "", err
	}
	// DEX MUST STAY UP FROM THE FIRST TOKEN TO THE LAST CHECK. Its signing keys live in memory, so a Dex that stops
	// between two steps comes back with new keys, and the catalog then refuses a token minted before as signed by no key
	// it can fetch. Started explicitly, so no step's end drops its last reference.
	if stack.Dex, err = stack.Dex.Start(ctx); err != nil {
		return "", err
	}
	bus, err := m.laneBus(ctx)
	if err != nil {
		return "", err
	}
	catalog := m.catalogService(src, stack, bus)

	return m.base(src).
		WithServiceBinding("catalog", catalog).
		WithServiceBinding("dex", stack.Dex).
		WithServiceBinding("openfga", stack.OpenFGA).
		WithEnvVariable("LANCE_E2E_AUTH_SERVER", "http://catalog:2333").
		WithEnvVariable("LANCE_E2E_DEX", "http://dex:5556/dex").
		// THE OUTSIDER IS THIS STACK'S, not the live estate's, and the default is not portable between
		// them. `topology.OUTSIDER` names `publisher@rask.internal` because on k3s the seed assigns bob
		// to acme's admins role, which makes him a project admin and therefore a dishonest 403 subject.
		// Neither exists here — this stack seeds no roles and no projects, and its Dex
		// (`.docker/dex.config.yaml`) knows exactly alice and bob. Measured 2026-09-24: the inherited
		// default failed both outsider legs at the TOKEN GRANT (`access_denied: Invalid username or
		// password`), so the lane reported an authorization result it had never reached.
		WithEnvVariable("LANCE_E2E_OUTSIDER", "bob@example.com").
		// The rename leg reads the store itself: a tuple left on a retired name is what the reconciler reports as a
		// ghost table, and no catalog door lists a store's raw tuples to a tenant.
		WithEnvVariable("LANCE_E2E_FGA", "http://openfga:8080").
		// Wait for the catalog's liveness, not just its port: uvicorn accepts before the lifespan is built, and a racing
		// first request reads as a wrong answer rather than as an unready service.
		WithExec([]string{"sh", "-c", `
for i in $(seq 1 90); do
  python -c "import urllib.request,sys; urllib.request.urlopen('http://catalog:2333/livez',timeout=2)" 2>/dev/null && exit 0
  sleep 2
done
echo "the catalog never became live"; exit 1`}).
		// The estate's first owner, which the chart's bootstrap hook seeds on a release and nothing seeds here: a
		// namespace is created by a caller holding can_create_namespace on its warehouse, the estate's own included.
		// After the wait above, since the store exists once the catalog has booted.
		WithExec([]string{"sh", "-c", "uv run --no-sync python scripts/lane_estate_owner.py " + laneIDP + "~alice"}).
		// The suite and the demo sign in as `rask-web`, a confidential client in `.docker/dex.config.yaml` as in the Dex
		// fixture, with its secret: the suite's `dex-secret` credential and the demo's `DEX_CLIENT_SECRET` both default to
		// the dev Dex's `lance-catalog-secret`, so neither is set here. Dagger's `WithEnvVariable(name, "")` leaves a
		// variable UNSET rather than empty (measured: the container reported `'<UNSET>'`), which is why no empty value is
		// passed that way either.
		With(func(c *dagger.Container) *dagger.Container {
			// `DEMO=1` on the retired script ran the narrated walkthrough instead of the assertions
			// against the SAME stack. Keeping it as a flag preserves that without a second function —
			// and a demo that stands up its own stack is how a demo drifts from what the tests prove.
			if demo {
				return c.WithExec([]string{"sh", "-c", "uv run --no-sync python scripts/governance_demo.py"})
			}
			// `--require-live`: a skip in a lane that stood its stack up is a test that ran nowhere, so it fails the lane.
			return c.WithExec([]string{"sh", "-c", "uv run --no-sync pytest tests/e2e-py/test_governance_e2e.py -v -rs --require-live"})
		}).
		Stdout(ctx)
}
