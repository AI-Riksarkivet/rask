package main

import (
	"context"
	"fmt"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

// THE UPGRADE LANE (ADR 0230 § 11, XC-243's second criterion). Where the schema-compatibility lane holds the previous
// release's catalog to this tree's schema through the lifecycle doors alone, this lane upgrades a whole release as an
// operator does, on an empty k3s with the governed stack, and drives every kind of record the catalog keeps through both
// images while they serve side by side.

// previousTag is the tag the previous release's catalog image is pushed under; this tree's is the chart's default, dev.
const previousTag = "previous"

// laneValues are the values both installs take on top of the governed stack's (scripts/stack_values.sh): maintenance's
// audit every minute, so an audit runs after the seed, during the hold and after the upgrade within the lane. The
// previous release keeps two catalog pods serving while the paused rollout holds one new pod beside them because the
// catalog's autoscaler holds its `minReplicas`, 2, and the lane's k3s runs no metrics-server to scale past it.
const laneValues = `maintenance:
  queue:
    auditSchedule: "0 * * * * *"
`

// previousValues are laneValues with the catalog image pinned to the previous release's; the upgrade composes its
// values afresh (--reset-values), so the pin does not survive it.
const previousValues = laneValues + `image:
  tags:
    lance-rest-catalog: ` + previousTag + `
`

// UpgradeFromPrevious installs the previous release on an empty cluster, makes an estate through its doors, upgrades
// the release to this tree, and fails on any record either image reads differently. Its stages run in one call:
//
//  1. images: the previous release's catalog image, built from the commit `deploy/upgrade-from.yaml` pins, and this
//     tree's, pushed to the session's registry as lance-rest-catalog:previous and :dev (the console is not built: the
//     lane installs without it, and the catalog's doors are what it drives);
//  2. install: the previous release's own scripts/install_from_empty.sh, fixtures and chart, on an empty k3s, with
//     authentication on;
//  3. seed: tests/e2e-py/upgrade_from_previous.py makes a project and warehouse, two namespaces, tables written by stock
//     pylance on vended credentials (a tag, several versions), a table in the trash, a role with an assignee granted on a
//     namespace, a direct grant on a table, a label, a data contract and a commit naming its run and inputs, and records
//     what the previous release reads them as; then one audit by the previous maintenance image is kept;
//  4. upgrade: `helm upgrade --reset-values --wait --wait-for-jobs` with this tree's chart, the maintenance worker's
//     rollout paused before it and the catalog's paused at its new ReplicaSet, so once the migration Job has run the
//     previous release's two catalog pods serve beside one new pod and its maintenance pods run alone on the new schema;
//     one catalog pod of each image reads the record, writes (rows, a commit naming its run and input, a grant, a drop
//     and an undrop), and reads the other's write; one audit by a previous maintenance pod is kept; every held pod's log
//     since the Job must hold no error; then both rollouts complete;
//  5. verify: through this tree's pods alone, the estate as both images left it, the trashed table undropped and read,
//     the estate declaration's tuples held; and neither the previous maintenance image's audit on the new schema nor
//     this tree's reports anything the audit after the seed did not.
//
// Returns the report: what was seeded, what each image served, and how long each stage took.
func (m *Rask) UpgradeFromPrevious(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", "chart/charts", "deploy/fixtures/*/chart/charts"]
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
	run := time.Now().UTC().Format(time.RFC3339Nano)
	clock := stageClock{started: time.Now()}

	registry, err := sessionRegistry(ctx, run)
	if err != nil {
		return "", err
	}
	if err := m.pushCatalogImages(ctx, registry, []catalogBuild{{tag: previousTag, tree: before, vcsRef: previous}, {tag: "dev", tree: src}}); err != nil {
		return "", err
	}
	clock.lap("images")

	kubeconfig := dag.CacheVolume("rask-upgrade-from-previous-kubeconfig-" + run)
	k3s, err := emptyCluster(registry, kubeconfig, run, withoutMetrics).Start(ctx)
	if err != nil {
		return "", fmt.Errorf("starting the cluster: %w", err)
	}
	// The previous tree's scripts install the previous release; its subcharts are vendored as its own `make k3s-deps`
	// vendors them, so its chart renders as that release's did.
	cluster := installer(withRenderableChart(m.base(src)), k3s, kubeconfig, run).
		WithDirectory("/prev", withRenderableChart(m.tools(before)).Directory("/src")).
		WithNewFile("/work/previous-values.yaml", previousValues).
		WithNewFile("/work/lane-values.yaml", laneValues).
		WithEnvVariable("WORK", "/work")
	installed, err := runScript(ctx, cluster.WithEnvVariable("CONSOLE_ENABLED", "false").WithEnvVariable("VALUES", "/work/previous-values.yaml"),
		"/prev/scripts/install_from_empty.sh", "the previous release's install ("+previous+")")
	if err != nil {
		return "", err
	}
	clock.lap("install the previous release")

	// The tokens' issuer and the store a vended credential names are the in-cluster names; one forwarder answers both.
	fixtures, err := cluster.
		WithExposedPort(5556).
		WithExposedPort(9000).
		AsService(dagger.ContainerAsServiceOpts{Args: []string{"bash", "-c", clusterReady +
			"kubectl port-forward --address 0.0.0.0 svc/rask-dex 5556:5556 & " +
			"kubectl port-forward --address 0.0.0.0 svc/rask-rustfs 9000:9000 & wait -n; exit 1"}}).
		Start(ctx)
	if err != nil {
		return "", fmt.Errorf("forwarding Dex and the store: %w", err)
	}
	lane := cluster.WithServiceBinding("rask-dex", fixtures).WithServiceBinding("rask-rustfs", fixtures)

	said := []string{"previous release " + previous + ", this tree's chart and image; " + lastLine(installed)}
	for _, step := range []string{"seed", "upgrade", "verify"} {
		var out string
		lane, out, err = ranScript(ctx, lane, "scripts/upgrade_from_previous.sh "+step, "the upgrade lane's "+step)
		if err != nil {
			return "", err
		}
		said = append(said, reported(out)...)
		clock.lap(step)
	}
	return strings.Join(append(said, clock.report()...), "\n"), nil
}

// catalogBuild is one tree's catalog image, pushed under tag, labelled with vcsRef (empty for this tree, as Image
// labels a build of the working tree).
type catalogBuild struct {
	tag    string
	tree   *dagger.Directory
	vcsRef string
}

// pushCatalogImages builds each of `builds` and pushes it to `registry` as library/lance-rest-catalog:<tag>, where the
// cluster pulls the bare reference the chart renders (image.localImages).
func (m *Rask) pushCatalogImages(ctx context.Context, registry *dagger.Service, builds []catalogBuild) error {
	pushed := make([]sessionImage, 0, len(builds))
	for _, build := range builds {
		pushed = append(pushed, sessionImage{
			ref:   catalogImageName + ":" + build.tag,
			image: m.Image(build.tree, "rest-catalog", "", build.vcsRef, "", nil, "").AsTarball(),
		})
	}
	return pushImages(ctx, registry, pushed)
}

// reported is the lines of a stage's output that report: the clients' phase lines and the scripts' `==>` lines.
func reported(out string) []string {
	var lines []string
	for line := range strings.SplitSeq(out, "\n") {
		for _, prefix := range []string{"==> ", "seed: ", "both: ", "after: ", "verify: ", "audits: "} {
			if strings.HasPrefix(line, prefix) {
				lines = append(lines, line)
				break
			}
		}
	}
	return lines
}

// lastLine is the last non-empty line of `out`.
func lastLine(out string) string {
	lines := strings.Split(strings.TrimSpace(out), "\n")
	return lines[len(lines)-1]
}

// stageClock times a lane's stages.
type stageClock struct {
	started time.Time
	last    time.Time
	laps    []string
}

// lap records the time since the previous lap, or since the start, as `name`'s.
func (c *stageClock) lap(name string) {
	from := c.last
	if from.IsZero() {
		from = c.started
	}
	c.last = time.Now()
	c.laps = append(c.laps, fmt.Sprintf("  %-30s %s", name, c.last.Sub(from).Round(time.Second)))
}

// report is every lap and the whole run's time.
func (c *stageClock) report() []string {
	return append(append([]string{"stage times:"}, c.laps...), fmt.Sprintf("  %-30s %s", "total", time.Since(c.started).Round(time.Second)))
}
