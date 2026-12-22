package main

import (
	"context"

	"dagger/rask/internal/dagger"
)

// bunImage is the bun the frontend gates run. A bump also moves `packageManager` in frontend/package.json and the
// builder stage of .docker/frontend.dockerfile.
const bunImage = "oven/bun:1.4.4-slim@sha256:1846adf22496bd711036aae8be147e57bdebbaea2e5264e3e0b5af1db187d9a4"

// frontendBase is the bun image with the source and the frontend workspace installed from its lockfile.
func (m *Rask) frontendBase(src *dagger.Directory) *dagger.Container {
	return dag.Container().
		From(bunImage).
		WithMountedCache("/root/.bun/install/cache", dag.CacheVolume("lance-ns-bun")).
		WithDirectory("/src", src, dagger.ContainerWithDirectoryOpts{
			Exclude: []string{
				// A developer's `.env` holds secrets and is no input of the gates.
				"**/.env",
				"**/.env.*",
				".git",
				"node_modules",
				"frontend/node_modules",
				"frontend/console/.svelte-kit",
				"frontend/console/build",
				"frontend/console/test-results",
			},
		}).
		WithWorkdir("/src/frontend").
		WithExec([]string{"bun", "install", "--frozen-lockfile"})
}

// Frontend runs the console's svelte-check, unit tests, lint and format check. Every gate runs, and the exit is non-zero
// if any failed. The Playwright suite needs a browser and has a CI job of its own.
func (m *Rask) Frontend(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	return m.frontendBase(src).
		WithExec([]string{"sh", "-c", `rc=0
for task in check test lint fmt:check; do
  echo "== bun run $task"
  bun run "$task" || { echo "!! $task failed"; rc=1; }
done
exit $rc`}).
		Stdout(ctx)
}
