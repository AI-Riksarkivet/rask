// Rask's build: its gates, images, end-to-end lanes and releases, each called as `dagger call <kebab-case-name>`.
package main

import (
	"dagger/rask/internal/dagger"
)

type Rask struct{}

// UvPythonImage is the Python and uv the gates run, at the digest the builder stage of .docker/rest-catalog.dockerfile
// names. Move both together.
const UvPythonImage = "ghcr.io/astral-sh/uv:python3.15-trixie-slim@sha256:3ee10471b12b57f6f86d03f68c44fbd4bb8d5540efa25ab3b89159e1216b1a70"

// base is tools with the workspace installed, so its callers run `uv run --no-sync`. `--all-packages` installs the
// members, which a bare `uv sync` of a workspace leaves out; `--locked` fails on a stale uv.lock instead of resolving
// again.
func (m *Rask) base(src *dagger.Directory) *dagger.Container {
	return m.tools(src).WithExec([]string{"uv", "sync", "--all-packages", "--locked"})
}

// tools is the uv image with the source, for a lane that runs scripts and charts and imports no workspace member.
func (m *Rask) tools(src *dagger.Directory) *dagger.Container {
	return dag.Container().
		From(UvPythonImage).
		WithMountedCache("/root/.cache/uv", dag.CacheVolume("rask-uv-cache")).
		WithDirectory("/src", src, dagger.ContainerWithDirectoryOpts{
			// `.dagger` stays in: some gates and tests read its files.
			Exclude: []string{"**/.env", "**/.env.*", ".venv", ".git", "node_modules", "frontend/node_modules"},
		}).
		WithWorkdir("/src")
}
