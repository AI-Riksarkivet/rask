package main

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

// A LANE'S CATALOG OPENS ITS DATABASE AS THE CHART'S DOES (ADR 0230): a Postgres holding the database `catalog`, made
// with its three base roles and the issuer by the statements the platform's DBA runs (the development fixture's own
// provision.sql), its schema applied by `python -m catalog.schema migrate` on a migrator credential, and the catalog
// connecting on a credential of its own, each in files at the path the chart mounts it. A credential is what the store's
// database engine issues in the estate: a login role of its own that expires, a member of one base role, made by the
// issuer with the engine's own creation statements (chart/files/database-credential.json). A catalog with no database,
// or one whose schema is not its image's revision, refuses to start, so a lane that skipped a step fails at the
// catalog's boot.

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
	// catalogDatabaseHost is the session hostname the lane binds the server as.
	catalogDatabaseHost = "catalog-postgres"
	// catalogDatabaseCredentialDir is where the chart mounts a credential's `username` and `password`
	// (`lance.databaseCredentialDir`), read by the process at every new connection.
	catalogDatabaseCredentialDir = "/var/run/secrets/rask/database"
	// catalogImageUser owns a credential mounted into the catalog's image: its numeric USER (.docker/rest-catalog.dockerfile),
	// which reads the file the secret mount leaves at mode 0400.
	catalogImageUser = "10001"
	// postgresImageUser is the stock image's `postgres` account, which its entrypoint drops to before it reads
	// POSTGRES_PASSWORD_FILE a second time, and as which the provisioning step runs, as the fixture's Job runs as uid 999.
	postgresImageUser = "postgres"
	// provisionSQL and provisionScript are the fixture's provisioning files, run unchanged: the script builds the
	// superuser's pgpass, waits for the server and runs the statements with the role names as psql variables.
	provisionSQL    = "deploy/fixtures/postgres/chart/files/provision.sql"
	provisionScript = "deploy/fixtures/postgres/chart/files/provision.sh"
	// databaseCredentialStatements holds the statements the store's database engine issues and revokes a credential with,
	// which the chart renders each engine role from.
	databaseCredentialStatements = "chart/files/database-credential.json"
)

// catalogDatabase is a lane's catalog database, provisioned, and the credentials the migrator and the catalog connect on.
type catalogDatabase struct {
	// image is the fixture's pinned Postgres image, whose psql a lane reads the database with.
	image string
	// run is the lane run that provisioned it, which keys every read a lane makes of it to that run.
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

// provisionedCatalogDatabase starts the fixture's pinned Postgres, provisions the database, its base roles and the issuer
// with provision.sql, and issues the migrator and the catalog a credential each, every step forced to finish before the
// next (`Sync`); its schema is applied by `migrate`.
//
// EVERY PASSWORD IS THIS RUN'S, and reaches each process as a file: the superuser's through POSTGRES_PASSWORD_FILE, the
// issuer's as the file provision.sql reads and the issuing step's pgpass, and each credential's at the chart's
// credential path. None is an environment variable or an argument.
//
// THE DATA DIRECTORY IS A PER-RUN VOLUME, for the reason the governed stack's stores keep one: a step that finishes drops
// the server to zero references and Dagger stops it, so the catalog starts it again and must find the database the
// steps made. The run's name also keeps Dagger from reusing a provisioning, issuing or migration exec of an earlier run
// against a server that never saw it.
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
		// The image's own volume from Postgres 18 on: its entrypoint keeps the data directory in `<major>/docker` under
		// /var/lib/postgresql and refuses to start with a mount at /var/lib/postgresql/data, which it reads as a volume
		// left from a major before 18 (docker-entrypoint.sh of the fixture's postgres:19.0, read 2026-12-12).
		WithMountedCache("/var/lib/postgresql", dag.CacheVolume("rask-catalog-database-"+run)).
		WithExposedPort(5432).
		WithDefaultArgs([]string{"docker-entrypoint.sh", "postgres"}).
		AsService()

	// pg_isready reaches the server over TCP, which the image's entrypoint opens only once its first initialisation is
	// done, so the step never provisions the temporary server that initialisation runs.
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

// migrate runs the release's migration Job (chart/templates/catalog-migrate.yaml) with `image`: the catalog image on the
// migrator's credential, naming the roles each revision grants to. It returns the line the Job ends its log with.
func (db *catalogDatabase) migrate(ctx context.Context, image *dagger.Container) (string, error) {
	return onDatabase(image, db.server, db.migrator).
		WithEnvVariable("RASK_DATABASE_CATALOG_ROLE", catalogDatabaseRole).
		WithEnvVariable("RASK_DATABASE_MAINTENANCE_ROLE", catalogDatabaseMaintain).
		WithExec([]string{"python", "-m", "catalog.schema", "migrate"}).
		Stdout(ctx)
}

// credentialStatements reads the engine's creation statements and turns them into psql's own variables: the login
// role's name, its password and its expiry, which OpenBao fills in the estate, become `:"name"`, `:'password'` and
// `:'expiration'`, and the base role the chart fills becomes `:"base"`, so no value is spliced into the SQL text.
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

// issueCredential runs the engine's creation statements on the catalog's database as the issuer, as the store's engine
// does at each issue, for a login role that expires a day from now.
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

// pgpassThen writes the pgpass file psql reads from the password `psqlOn` mounts, before the command it prefixes, so no
// password is passed on a command line or in the environment.
const pgpassThen = `umask 077; printf '*:*:*:%s:%s\n' "$PGUSER" "$(sed 's/[\\:]/\\&/g' /run/secrets/database-login/password)" > "$PGPASSFILE" && `

// psqlOn is a container of the database's `image` that reaches the catalog's database as `user`, on `password`, for
// a command prefixed by `pgpassThen`. `run` keys it to one lane run, so a later run asks the database again rather than
// reading an answer the engine cached.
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

// attach connects a catalog container to the database on the catalog's credential, with the pool the chart's defaults
// size (`postgres.catalog.pool`).
func (db *catalogDatabase) attach(ctr *dagger.Container) *dagger.Container {
	return onDatabase(ctr, db.server, db.catalog).
		WithEnvVariable("RASK_DATABASE_POOL_SIZE", "4").
		WithEnvVariable("RASK_DATABASE_ACQUIRE_TIMEOUT_SECONDS", "5").
		WithEnvVariable("RASK_DATABASE_RECYCLE_SECONDS", "900")
}

// onDatabase gives `ctr` the database as the chart gives a pod that connects on `credential` (`lance.databaseEnv`,
// `lance.databaseCredential`): the server's address, the database, the base role it acts as, and the credential's files.
// The lane's server is a development stand-in that serves no TLS, dialled as the chart dials the development fixture.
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
