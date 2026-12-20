package main

import (
	"context"
	"fmt"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

// THE BACKUP-AND-RESTORE LANE (XC-243's fifth criterion, docs/runbooks/RUNBOOK-restore.md). rask runs no backup of the
// platform's Postgres or object store (ADR 0228); it documents the restore point those backups must make together and
// proves it here: the development form of the runbook's steps (scripts/estate_backup.sh, which runs only against the
// development fixtures) backs up an estate this tree made, the stores are
// lost and replaced empty, and the restore must bring back exactly what was backed up, discarding what was written
// after, and take writes again.

// awsCLIImage is the S3 client scripts/estate_backup.sh runs: the one the store fixture's bucket-events CronJob runs
// (deploy/fixtures/rustfs/chart/values.yaml, `amazon/aws-cli:2.39.6`, its multi-arch index).
const awsCLIImage = "amazon/aws-cli:2.39.6@sha256:eccdb3ec77e159d43ca6a750a70738c546883138be7f094498294a1477ec7e42"

// backupRestoreValues are the values the lane's release takes on top of the governed stack's (scripts/stack_values.sh):
// maintenance's audit every minute, so an audit runs after the seed and after the restore within the lane. Vended
// credentials keep their 900 s, which the backup and the restore wait out inside the window: a shorter one is no
// session RustFS issues (an STS duration under 900 s, measured 2026-12-12: the warehouse door's probe answered 503).
const backupRestoreValues = `maintenance:
  queue:
    auditSchedule: "0 * * * * *"
`

// storeForward forwards the store's S3 port while its pod is replaced: `kubectl port-forward` binds one pod and keeps
// listening after that pod is gone (docs/agents/lessons.md), so the forward is started again whenever the pod named
// rask-rustfs-0 changes its uid or the forward ends.
const storeForward = `while :; do
  uid="$(kubectl get pod rask-rustfs-0 -o jsonpath='{.metadata.uid}' 2>/dev/null || true)"
  if [ -z "$uid" ]; then sleep 2; continue; fi
  kubectl port-forward --address 0.0.0.0 pod/rask-rustfs-0 9000:9000 & pf=$!
  while kill -0 "$pf" 2>/dev/null && [ "$(kubectl get pod rask-rustfs-0 -o jsonpath='{.metadata.uid}' 2>/dev/null || true)" = "$uid" ]; do sleep 2; done
  kill "$pf" 2>/dev/null || true; wait "$pf" 2>/dev/null || true
done`

// BackupRestore installs this tree on an empty cluster, makes an estate through its doors, backs it up by the runbook,
// writes more, replaces the Postgres server and the object store with empty ones, restores by the runbook, and fails on
// any record that is not as it was backed up. Its stages run in one call:
//
//  1. image: this tree's catalog image, pushed to the session's registry;
//  2. install: scripts/install_from_empty.sh on an empty k3s, authentication on;
//  3. seed: tests/e2e-py/upgrade_from_previous.py's estate (tables in several versions with a tag, the trash, a role, a
//     direct grant, a label, a contract, provenance), recorded, and one audit kept;
//  4. backup: the read-only window opened through the release, scripts/estate_backup.sh backup (OpenFGA's database and
//     the catalog's dumped, every bucket and its tags copied), the window closed;
//  5. after: a write of every kind through the doors (rows, a run-naming commit, a grant, an undrop, a drop, a table);
//  6. destroy: the window opened, the Postgres and store fixtures uninstalled with their volumes and installed again
//     empty;
//  7. restore: scripts/estate_backup.sh restore (the databases, the buckets and their tags, a new database credential
//     for every consumer, the store's event configuration), then the window closed, rolling every pod;
//  8. verify: the estate reads exactly as seeded, nothing written after the backup survives, the declaration's tuples
//     are held, the restored estate takes writes, the audit reports nothing the one before the backup did not, and no
//     restored pod logs an ERROR.
//
// Returns the report: what each stage did, and how long it took.
func (m *Rask) BackupRestore(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", "chart/charts", "deploy/fixtures/*/chart/charts"]
	// +defaultPath="/"
	src *dagger.Directory,
) (string, error) {
	run := time.Now().UTC().Format(time.RFC3339Nano)
	clock := stageClock{started: time.Now()}

	registry, err := sessionRegistry(ctx, run)
	if err != nil {
		return "", err
	}
	if err := m.pushCatalogImages(ctx, registry, []catalogBuild{{tag: "dev", tree: src}}); err != nil {
		return "", err
	}
	clock.lap("image")

	kubeconfig := dag.CacheVolume("rask-backup-restore-kubeconfig-" + run)
	k3s, err := emptyCluster(registry, kubeconfig, run, withoutMetrics).Start(ctx)
	if err != nil {
		return "", fmt.Errorf("starting the cluster: %w", err)
	}
	cluster := installer(withRenderableChart(m.base(src)), k3s, kubeconfig, run).
		WithDirectory("/usr/local/aws-cli", dag.Container().From(awsCLIImage).Directory("/usr/local/aws-cli")).
		WithEnvVariable("PATH", "/usr/local/aws-cli/v2/current/bin:${PATH}", dagger.ContainerWithEnvVariableOpts{Expand: true}).
		WithNewFile("/work/lane-values.yaml", backupRestoreValues).
		WithEnvVariable("WORK", "/work").
		WithEnvVariable("STORE_ENDPOINT", "http://rask-rustfs:9000")
	installed, err := runScript(ctx, cluster.WithEnvVariable("CONSOLE_ENABLED", "false").WithEnvVariable("VALUES", "/work/lane-values.yaml"),
		"scripts/install_from_empty.sh", "this tree's install")
	if err != nil {
		return "", err
	}
	clock.lap("install")

	// The tokens' issuer and the store a vended credential names are the in-cluster names; one forwarder answers both.
	fixtures, err := cluster.
		WithExposedPort(5556).
		WithExposedPort(9000).
		AsService(dagger.ContainerAsServiceOpts{Args: []string{"bash", "-c", clusterReady +
			"kubectl port-forward --address 0.0.0.0 svc/rask-dex 5556:5556 & (" + storeForward + ") & wait -n; exit 1"}}).
		Start(ctx)
	if err != nil {
		return "", fmt.Errorf("forwarding Dex and the store: %w", err)
	}
	lane := cluster.WithServiceBinding("rask-dex", fixtures).WithServiceBinding("rask-rustfs", fixtures)

	said := []string{"this tree's chart and image; " + lastLine(installed)}
	// The backup's dumps hold the estate's records: the four steps that write and read them run in one exec, on a
	// mount no layer keeps, so no engine cache holds a copy once the lane ends.
	for _, steps := range []string{"seed", "backup after destroy restore", "verify"} {
		stage := lane
		if strings.HasPrefix(steps, "backup") {
			stage = lane.WithMountedTemp("/work/backup")
		}
		var out string
		stage, out, err = ranScript(ctx, stage, "scripts/backup_restore.sh "+steps, "the backup-and-restore lane's "+steps)
		if err != nil {
			return "", err
		}
		lane = stage
		said = append(said, reported(out)...)
		clock.lap(steps)
	}
	return strings.Join(append(said, clock.report()...), "\n"), nil
}
