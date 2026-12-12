package main

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"

	"dagger/rask/internal/dagger"
)

// THE SCHEMA-COMPATIBILITY LANE (ADR 0230 § 11). The release's migration Job and its Deployments are applied together,
// so the previous release's catalog pods keep serving against the schema this tree's Job applies until they are
// replaced, and a previous-release pod that restarts during the roll starts against it when the schema's floor allows.
// The lane proves both on real services: the previous release's own image and its own lifecycle e2e module, against
// this tree's schema, with the bytes on RustFS and the records in a database provisioned as the fixture provisions it.

// upgradeFromPin is the committed pin naming the previous release's commit.
const upgradeFromPin = "deploy/upgrade-from.yaml"

// floorRevision is the revision that made the schema record its floor (`rask.schema_floor`): an image whose chain lacks
// it has no floor code and refuses every schema ahead of it.
const floorRevision = "0033"

// upgradeFromSHA reads the pin's `sha:` line: a full commit id, which a git repository resolves offline.
var upgradeFromSHA = regexp.MustCompile(`(?m)^[ \t]+sha:[ \t]*([0-9a-f]{40})[ \t]*$`)

// listRevisions prints an image's revision chain, from its own installed revisions, in any image of the catalog:
// Alembic and the `catalog.migrations` package are all it reads.
const listRevisions = `from alembic.config import Config
from alembic.script import ScriptDirectory
config = Config()
config.set_main_option("script_location", "catalog:migrations")
print(" ".join(script.revision for script in ScriptDirectory.from_config(config).walk_revisions()))`

// SchemaCompat upgrades a database from the previous release to this tree with the previous release's catalog serving
// throughout, and fails when this tree's schema breaks what the previous release's lifecycle e2e module drives through
// that catalog (namespace and table create, insert, read, update, tag, drop, with authentication off). A break outside
// those doors, a closed value set a new pod writes and an old one reads, and the maintenance image are not driven here;
// they stay with the author and review until the upgrade lane of XC-243's second criterion drives them. The lane:
//
//  1. builds the previous release's catalog image from the commit `deploy/upgrade-from.yaml` pins, read from the
//     repository's own history, with the same dockerfile driver as every image (`Image`);
//  2. provisions the catalog's database as the fixture does, migrates it to the previous release's head with that image,
//     and starts that image's catalog on it with its tables on RustFS;
//  3. applies this tree's migration with this tree's image while that catalog keeps serving;
//  4. runs the previous release's own lifecycle e2e module through that still-running catalog;
//  5. stops it and starts the previous image again: its init step (`catalog.schema wait`) must start exactly when the
//     floor the schema records says it may, and when it starts, the lifecycle module runs through the new instance too.
//
// The verdict in step 5 is read from the schema, not assumed: the previous image starts when its chain holds the floor
// revision and the recorded floor, and refuses otherwise, which is the start rule of `catalog.core.schema` and the
// refusal of every image built before the floor existed.
func (m *Rask) SchemaCompat(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/test-results", "**/playwright-report",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache"]
	// +defaultPath="/"
	src *dagger.Directory,
	// The repository whose history holds the previous release's commit: this checkout's own by default; from a linked
	// worktree, pass the common git directory (`git rev-parse --path-format=absolute --git-common-dir`).
	// +defaultPath="/"
	repo *dagger.GitRepository,
	// The previous release's full commit id; the pin in deploy/upgrade-from.yaml by default.
	// +optional
	previous string,
) (string, error) {
	if previous == "" {
		pinned, err := pinnedPrevious(ctx, src.File(upgradeFromPin))
		if err != nil {
			return "", err
		}
		previous = pinned
	}
	before := repo.Commit(previous).Tree()
	beforeImage := m.Image(before, "rest-catalog", "", previous, "", nil, "")
	image := m.Image(src, "rest-catalog", "", "", "", nil, "")
	run := runToken()

	identity := m.laneIdentity(src)
	rustfs := laneRustfs(identity, "rask-schema-compat-rustfs-"+run)
	if err := m.provisionLaneStore(ctx, src, rustfs, "rustfs"); err != nil {
		return "", err
	}
	db, err := m.provisionedCatalogDatabase(ctx, src)
	if err != nil {
		return "", err
	}
	if _, err := db.migrate(ctx, beforeImage); err != nil {
		return "", fmt.Errorf("migrating with the previous release %s: %w", previous, err)
	}
	beforeChain, err := revisionChain(ctx, beforeImage)
	if err != nil {
		return "", err
	}

	serving, err := onLaneRustfs(db.attach(beforeImage), rustfs, identity).
		WithEnvVariable("RASK_LANE_INSTANCE", "serving-"+run).
		AsService().
		Start(ctx)
	if err != nil {
		return "", fmt.Errorf("starting the previous release's catalog: %w", err)
	}

	migrated, err := db.migrate(ctx, image)
	if err != nil {
		return "", fmt.Errorf("migrating with this tree while the previous catalog serves: %w", err)
	}
	held, err := db.schemaState(ctx)
	if err != nil {
		return "", err
	}

	served, err := m.previousLifecycle(ctx, before, serving)
	if err != nil {
		return "", fmt.Errorf("the previous release's lifecycle through its catalog still running on this tree's schema: %w", err)
	}
	if _, err := serving.Stop(ctx); err != nil {
		return "", fmt.Errorf("stopping the previous release's catalog: %w", err)
	}

	expected := restartVerdict(beforeChain, held)
	restarted, err := restartPrevious(ctx, db, beforeImage, run)
	if err != nil {
		return "", err
	}
	refusedForTheSchema := restarted.starts || strings.Contains(restarted.said, "which this image does not know")
	if restarted.starts != expected.starts || !refusedForTheSchema {
		return "", fmt.Errorf("the previous release's catalog restarted against revision %s (floor %s): expected %s, it %s: %s",
			held.revision,
			held.floor,
			expected,
			restarted,
			restarted.said,
		)
	}
	report := []string{
		"previous release " + previous + " (head " + beforeChain[0] + ")",
		strings.TrimSpace(migrated) + " (floor " + held.floor + ")",
		"the previous release's lifecycle passed through its catalog serving on that schema",
		"its restart " + restarted.String() + ", as the floor predicts: " + expected.why,
	}
	if restarted.starts {
		again := onLaneRustfs(db.attach(beforeImage), rustfs, identity).
			WithEnvVariable("RASK_LANE_INSTANCE", "restarted-"+run).
			AsService()
		if _, err := m.previousLifecycle(ctx, before, again); err != nil {
			return "", fmt.Errorf("the previous release's lifecycle through its restarted catalog: %w", err)
		}
		report = append(report, "the previous release's lifecycle passed through its restarted catalog")
	}
	return strings.Join(append(report, served), "\n"), nil
}

// pinnedPrevious reads the previous release's commit from the pin.
func pinnedPrevious(ctx context.Context, pin *dagger.File) (string, error) {
	contents, err := pin.Contents(ctx)
	if err != nil {
		return "", fmt.Errorf("reading %s: %w", upgradeFromPin, err)
	}
	found := upgradeFromSHA.FindStringSubmatch(contents)
	if found == nil {
		return "", fmt.Errorf("no `sha: <40 hex>` line under `previous:` in %s", upgradeFromPin)
	}
	return found[1], nil
}

// errImageCarriesNoRevision is an image of the catalog whose chain is empty.
var errImageCarriesNoRevision = errors.New("the image carries no revision of the catalog's schema")

// revisionChain is the revisions `image` carries, its head first.
func revisionChain(ctx context.Context, image *dagger.Container) ([]string, error) {
	out, err := image.WithExec([]string{"python", "-c", listRevisions}).Stdout(ctx)
	if err != nil {
		return nil, fmt.Errorf("listing the image's revisions: %w", err)
	}
	chain := strings.Fields(out)
	if len(chain) == 0 {
		return nil, errImageCarriesNoRevision
	}
	return chain, nil
}

// previousLifecycle runs the previous release's own lifecycle e2e module, from its tree, through `catalog`.
func (m *Rask) previousLifecycle(ctx context.Context, before *dagger.Directory, catalog *dagger.Service) (string, error) {
	return m.base(before).
		WithServiceBinding("catalog", catalog).
		WithEnvVariable("LANCE_REST_E2E_URL", "http://catalog:2333").
		// `--require-live`: a skip in a lane that stood its stack up is a test that ran nowhere, so it fails the lane.
		WithExec([]string{"uv", "run", "--no-sync", "pytest", "tests/e2e-py/test_e2e.py", "-q", "-rs", "--require-live"}).
		Stdout(ctx)
}

// schemaHeld is what the database records of its schema: its revision and its floor ("none" before revision 0033).
type schemaHeld struct {
	revision string
	floor    string
}

// schemaState reads the revision and the floor as the catalog's base role, as a pod's init step reads them.
func (db *catalogDatabase) schemaState(ctx context.Context) (schemaHeld, error) {
	const query = "SELECT version_num, coalesce((SELECT serves_from FROM rask.schema_floor), 'none') FROM rask.alembic_version"
	out, err := psqlOn(db.image, db.server, db.catalog.username, db.catalog.password, db.run).
		WithExec([]string{"sh", "-c", pgpassThen + `psql -X -q -A -t -F ' ' -v ON_ERROR_STOP=1 -c "SET ROLE $1" -c "$2"`,
			"read", db.catalog.base, query}).
		Stdout(ctx)
	if err != nil {
		return schemaHeld{}, fmt.Errorf("reading the schema's revision and floor: %w", err)
	}
	fields := strings.Fields(out)
	if len(fields) != 2 {
		return schemaHeld{}, fmt.Errorf("reading the schema's revision and floor: unexpected answer %q", out)
	}
	return schemaHeld{revision: fields[0], floor: fields[1]}, nil
}

// verdict is whether a previous-image pod starts against the schema, and why.
type verdict struct {
	starts bool
	why    string
	said   string
}

func (v verdict) String() string {
	if v.starts {
		return "starts"
	}
	return "is refused"
}

// restartVerdict is what the start rule predicts for an image whose revisions are `chain` against the schema `held`,
// which this tree's migration applied: at or ahead of that image's head, never behind it, since this tree's chain extends
// the previous release's. A refusal the lane accepts is therefore always the ahead refusal.
func restartVerdict(chain []string, held schemaHeld) verdict {
	switch {
	case held.revision == chain[0]:
		return verdict{starts: true, why: "the schema is at the previous image's own head"}
	case !slices.Contains(chain, floorRevision):
		return verdict{starts: false, why: "the previous image predates the schema floor (revision " + floorRevision + ") and refuses every schema ahead of it"}
	case slices.Contains(chain, held.floor):
		return verdict{starts: true, why: "the floor " + held.floor + " is in the previous image's chain"}
	default:
		return verdict{starts: false, why: "the floor " + held.floor + " is above the previous image's head"}
	}
}

// restartPrevious runs a restarted previous-image pod's init step, `python -m catalog.schema wait`, as the catalog's
// base role, and reads whether it starts: exit 0, or exit 1 on the line it refused with.
func restartPrevious(ctx context.Context, db *catalogDatabase, image *dagger.Container, run string) (verdict, error) {
	wait := onDatabase(image, db.server, db.catalog).
		WithEnvVariable("RASK_DATABASE_SCHEMA_WAIT_SECONDS", "30").
		WithEnvVariable("RASK_LANE_INSTANCE", "restart-"+run).
		WithExec([]string{"python", "-m", "catalog.schema", "wait"}, dagger.ContainerWithExecOpts{Expect: dagger.ReturnTypeAny})
	code, err := wait.ExitCode(ctx)
	if err != nil {
		return verdict{}, fmt.Errorf("restarting the previous release's catalog: %w", err)
	}
	stdout, err := wait.Stdout(ctx)
	if err != nil {
		return verdict{}, fmt.Errorf("reading the restarted init step's output: %w", err)
	}
	stderr, err := wait.Stderr(ctx)
	if err != nil {
		return verdict{}, fmt.Errorf("reading the restarted init step's errors: %w", err)
	}
	switch code {
	case 0:
		return verdict{starts: true, said: strings.TrimSpace(stdout)}, nil
	case 1:
		return verdict{starts: false, said: strings.TrimSpace(stderr)}, nil
	default:
		return verdict{}, fmt.Errorf("the previous release's init step exited %d: %s", code, strings.TrimSpace(stderr))
	}
}
