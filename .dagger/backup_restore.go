package main

import (
	"context"
	"fmt"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

// awsCLIImage is the S3 client scripts/estate_backup.sh runs, which the rustfs fixture pins too.
const awsCLIImage = "amazon/aws-cli:2.39.6@sha256:eccdb3ec77e159d43ca6a750a70738c546883138be7f094498294a1477ec7e42"

// backupRestoreValues run maintenance's audit every minute, so one runs after the seed and one after the restore. Vended
// credentials keep their 900 s, which the lane waits out twice: RustFS issues no shorter session.
const backupRestoreValues = `maintenance:
  queue:
    auditSchedule: "0 * * * * *"
`

// storeForward forwards the store's S3 port across a replacement of its pod: `kubectl port-forward` binds one pod and
// keeps listening after that pod is gone, so it is started again whenever the pod's uid changes.
const storeForward = `while :; do
  uid="$(kubectl get pod rask-rustfs-0 -o jsonpath='{.metadata.uid}' 2>/dev/null || true)"
  if [ -z "$uid" ]; then sleep 2; continue; fi
  kubectl port-forward --address 0.0.0.0 pod/rask-rustfs-0 9000:9000 & pf=$!
  while kill -0 "$pf" 2>/dev/null && [ "$(kubectl get pod rask-rustfs-0 -o jsonpath='{.metadata.uid}' 2>/dev/null || true)" = "$uid" ]; do sleep 2; done
  kill "$pf" 2>/dev/null || true; wait "$pf" 2>/dev/null || true
done`

// BackupRestore checks docs/runbooks/RUNBOOK-restore.md on an empty cluster: it installs this tree, seeds an estate,
// backs it up, writes more, replaces Postgres and the object store with empty ones and restores. It fails where the
// estate is not exactly as backed up or takes no writes afterwards. The stages are in scripts/backup_restore.sh.
//
// Returns what each stage did and how long it took.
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
	// The dumps hold the estate's records, so the steps that touch them run in one exec on a temporary mount, which the
	// engine's cache keeps no copy of.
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
