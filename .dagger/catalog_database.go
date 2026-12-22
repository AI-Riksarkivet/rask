package main

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

// A lane's catalog opens its database as the chart's does: the fixture's provision.sql makes the base roles and the
// issuer, the issuer makes each credential with the secret store engine's own statements
// (chart/files/database-credential.json), and the schema is migrated before the catalog starts.

// The names the chart's defaults give (chart/values.yaml `postgres.catalog`, mirrored by the fixture's `catalog`).
const (
	catalogDatabaseName     = "catalog"
	catalogDatabaseMigrator = "rask_migrator"
	catalogDatabaseRole     = "rask_catalog"
	catalogDatabaseMaintain = "rask_maintenance"
	catalogDatabaseIssuer   = "rask_issuer"
	catalogDatabaseEnder    = "rask_session_ender"
)

const (
	catalogDatabaseHost = "catalog-postgres"
	// catalogDatabaseCredentialDir is where the chart mounts a credential (`lance.databaseCredentialDir`).
	catalogDatabaseCredentialDir = "/var/run/secrets/rask/database"
	// catalogImageUser is the USER of .docker/rest-catalog.dockerfile, which must own a mounted secret to read it.
	catalogImageUser = "10001"
	// postgresImageUser must own the password file: the image's entrypoint reads it again after dropping to this account.
	postgresImageUser = "postgres"
	provisionSQL      = "deploy/fixtures/postgres/chart/files/provision.sql"
	provisionScript   = "deploy/fixtures/postgres/chart/files/provision.sh"
	// databaseCredentialStatements holds the statements the secret store's database engine issues a credential with.
	databaseCredentialStatements = "chart/files/database-credential.json"
)

// catalogDatabase is a lane's catalog database, provisioned, and the credentials the migrator and the catalog connect on.
type catalogDatabase struct {
	// image is the Postgres image, whose psql a lane reads the database with.
	image string
	// run is the runToken of the lane, without which Dagger answers a read from its cache.
	run      string
	server   *dagger.Service
	migrator databaseCredential
	catalog  databaseCredential
}

// databaseCredential is one issued login role: its name, the base role it is a member of and acts as, and its password.
type databaseCredential struct {
	username string
	base     string
	password *dagger.Secret
}

// catalogDatabase is provisionedCatalogDatabase with the schema migrated by this tree's catalog image.
func (m *Rask) catalogDatabase(ctx context.Context, src *dagger.Directory) (*catalogDatabase, error) {
	db, err := m.provisionedCatalogDatabase(ctx, src)
	if err != nil {
		return nil, err
	}
	if _, err := db.migrate(ctx, m.Image(src, "rest-catalog", "", "", "", nil, "")); err != nil {
		return nil, err
	}
	return db, nil
}

// provisionedCatalogDatabase starts the fixture's Postgres, provisions it, and issues the migrator and the catalog a
// credential each. Its schema is not yet migrated. Every password is made for the run and reaches each process as a file,
// never as an environment variable or an argument. The data directory is a per-run volume, as governedStack's are.
func (m *Rask) provisionedCatalogDatabase(ctx context.Context, src *dagger.Directory) (*catalogDatabase, error) {
	image, _, err := postgresImage(ctx, src.File(postgresValues))
	if err != nil {
		return nil, err
	}
	statements, err := credentialStatements(ctx, src.File(databaseCredentialStatements))
	if err != nil {
		return nil, err
	}
	passwords := map[string]*dagger.Secret{}
	for _, name := range []string{"superuser", "issuer", "migrator", "catalog"} {
		if passwords[name], err = sessionSecret("catalog-database-" + name); err != nil {
			return nil, err
		}
	}
	owned := dagger.ContainerWithMountedSecretOpts{Owner: postgresImageUser}
	run := runToken()

	server := dag.Container().
		From(image).
		WithMountedSecret("/run/secrets/postgres/password", passwords["superuser"], owned).
		WithEnvVariable("POSTGRES_PASSWORD_FILE", "/run/secrets/postgres/password").
		// From Postgres 18 the image refuses to start with a mount at /var/lib/postgresql/data.
		WithMountedCache("/var/lib/postgresql", dag.CacheVolume("rask-catalog-database-"+run)).
		WithExposedPort(5432).
		WithDefaultArgs([]string{"docker-entrypoint.sh", "postgres"}).
		AsService()

	// The script waits over TCP, which the image opens only after its first initialisation, so it never provisions the
	// temporary server that initialisation runs.
	if _, err := dag.Container().
		From(image).
		WithUser(postgresImageUser).
		WithServiceBinding(catalogDatabaseHost, server).
		WithFile("/etc/rask/provision/provision.sql", src.File(provisionSQL)).
		WithFile("/etc/rask/provision/provision.sh", src.File(provisionScript)).
		WithMountedSecret("/run/secrets/postgres-superuser/password", passwords["superuser"], owned).
		WithMountedSecret("/run/secrets/database-issuer/password", passwords["issuer"], owned).
		WithEnvVariable("PGHOST", catalogDatabaseHost).
		WithEnvVariable("PGUSER", "postgres").
		WithEnvVariable("PGDATABASE", "postgres").
		WithEnvVariable("PGPASSFILE", "/tmp/pgpass").
		WithEnvVariable("PGCONNECT_TIMEOUT", "5").
		WithExec([]string{"sh", "/etc/rask/provision/provision.sh",
			catalogDatabaseMigrator, catalogDatabaseRole, catalogDatabaseMaintain, catalogDatabaseIssuer, catalogDatabaseEnder, catalogDatabaseName}).
		Sync(ctx); err != nil {
		return nil, err
	}

	credentials := map[string]databaseCredential{}
	for consumer, base := range map[string]string{"migrator": catalogDatabaseMigrator, "catalog": catalogDatabaseRole} {
		credential := databaseCredential{username: "v-lane-" + consumer + "-" + run, base: base, password: passwords[consumer]}
		if err := issueCredential(ctx, image, server, statements, passwords["issuer"], credential, run); err != nil {
			return nil, fmt.Errorf("issuing the %s's database credential: %w", consumer, err)
		}
		credentials[consumer] = credential
	}

	return &catalogDatabase{image: image, run: run, server: server, migrator: credentials["migrator"], catalog: credentials["catalog"]}, nil
}

// migrate runs what the release's migration Job runs (chart/templates/catalog-migrate.yaml), with the catalog `image`, and
// returns its output.
func (db *catalogDatabase) migrate(ctx context.Context, image *dagger.Container) (string, error) {
	return onDatabase(image, db.server, db.migrator).
		WithEnvVariable("RASK_DATABASE_CATALOG_ROLE", catalogDatabaseRole).
		WithEnvVariable("RASK_DATABASE_MAINTENANCE_ROLE", catalogDatabaseMaintain).
		WithExec([]string{"python", "-m", "catalog.schema", "migrate"}).
		Stdout(ctx)
}

// credentialStatements reads the engine's creation statements and turns their template fields into psql variables, so psql
// quotes the values.
func credentialStatements(ctx context.Context, file *dagger.File) (string, error) {
	contents, err := file.Contents(ctx)
	if err != nil {
		return "", err
	}
	var parsed struct {
		Creation []string `json:"creation_statements"`
	}
	if err := json.Unmarshal([]byte(contents), &parsed); err != nil {
		return "", fmt.Errorf("reading %s: %w", databaseCredentialStatements, err)
	}
	if len(parsed.Creation) == 0 {
		return "", fmt.Errorf("%s holds no creation_statements", databaseCredentialStatements)
	}
	variables := strings.NewReplacer(`"{{name}}"`, `:"name"`, `'{{password}}'`, `:'password'`, `'{{expiration}}'`, `:'expiration'`, `{{base}}`, `:"base"`)
	sql := variables.Replace(strings.Join(parsed.Creation, "\n"))
	if strings.Contains(sql, "{{") {
		return "", fmt.Errorf("%s names a template field this lane does not fill: %s", databaseCredentialStatements, sql)
	}
	return sql, nil
}

// issueCredential runs the creation statements as the issuer, for a login role that expires a day from now.
func issueCredential(ctx context.Context, image string, server *dagger.Service, statements string, issuer *dagger.Secret, credential databaseCredential, run string) error {
	script := "\\set ON_ERROR_STOP on\n\\set password `cat /run/secrets/credential/password`\n" + statements + "\n"
	_, err := psqlOn(image, server, catalogDatabaseIssuer, issuer, run).
		WithNewFile("/etc/rask/issue/issue.sql", script).
		WithMountedSecret("/run/secrets/credential/password", credential.password, dagger.ContainerWithMountedSecretOpts{Owner: postgresImageUser}).
		WithExec([]string{"sh", "-c", pgpassThen + `psql -X -q -v name="$1" -v base="$2" -v expiration="$3" -f /etc/rask/issue/issue.sql`,
			"issue", credential.username, credential.base, time.Now().UTC().Add(24 * time.Hour).Format("2006-01-02 15:04:05+00")}).
		Sync(ctx)
	return err
}

// pgpassThen writes the pgpass file from the password `psqlOn` mounts, then runs the command it prefixes.
const pgpassThen = `umask 077; printf '*:*:*:%s:%s\n' "$PGUSER" "$(sed 's/[\\:]/\\&/g' /run/secrets/database-login/password)" > "$PGPASSFILE" && `

// psqlOn is a container of `image` that reaches the catalog's database as `user`, for a command prefixed by `pgpassThen`.
// `run` keys it to one lane run, so a later run does not get an answer Dagger cached.
func psqlOn(image string, server *dagger.Service, user string, password *dagger.Secret, run string) *dagger.Container {
	return dag.Container().
		From(image).
		WithUser(postgresImageUser).
		WithServiceBinding(catalogDatabaseHost, server).
		WithMountedSecret("/run/secrets/database-login/password", password, dagger.ContainerWithMountedSecretOpts{Owner: postgresImageUser}).
		WithEnvVariable("PGHOST", catalogDatabaseHost).
		WithEnvVariable("PGUSER", user).
		WithEnvVariable("PGDATABASE", catalogDatabaseName).
		WithEnvVariable("PGPASSFILE", "/tmp/pgpass").
		WithEnvVariable("PGCONNECT_TIMEOUT", "5").
		WithEnvVariable("RASK_LANE_RUN", run)
}

// attach connects a catalog container to the database on the catalog's credential, with the pool size of the chart's
// `postgres.catalog.pool`.
func (db *catalogDatabase) attach(ctr *dagger.Container) *dagger.Container {
	return onDatabase(ctr, db.server, db.catalog).
		WithEnvVariable("RASK_DATABASE_POOL_SIZE", "4").
		WithEnvVariable("RASK_DATABASE_ACQUIRE_TIMEOUT_SECONDS", "5").
		WithEnvVariable("RASK_DATABASE_RECYCLE_SECONDS", "900")
}

// onDatabase gives `ctr` what the chart gives a pod that connects on `credential` (`lance.databaseEnv`,
// `lance.databaseCredential`). The lane's server serves no TLS.
func onDatabase(ctr *dagger.Container, server *dagger.Service, credential databaseCredential) *dagger.Container {
	return ctr.
		WithServiceBinding(catalogDatabaseHost, server).
		WithNewFile(catalogDatabaseCredentialDir+"/username", credential.username).
		WithMountedSecret(catalogDatabaseCredentialDir+"/password", credential.password, dagger.ContainerWithMountedSecretOpts{Owner: catalogImageUser}).
		WithEnvVariable("RASK_DATABASE_HOST", catalogDatabaseHost).
		WithEnvVariable("RASK_DATABASE_PORT", "5432").
		WithEnvVariable("RASK_DATABASE_NAME", catalogDatabaseName).
		WithEnvVariable("RASK_DATABASE_CREDENTIALS_DIR", catalogDatabaseCredentialDir).
		WithEnvVariable("RASK_DATABASE_ROLE", credential.base).
		WithEnvVariable("RASK_DATABASE_SSLMODE", "disable")
}
