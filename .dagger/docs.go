package main

import (
	"context"

	"dagger/rask/internal/dagger"
)

// Docs builds the documentation site (zensical.toml) and returns it. It fails on a dead link, a missing picture or a page
// that does not build. The tools are pinned by hash, because the site they write is published.
func (m *Rask) Docs(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (*dagger.Directory, error) {
	return m.tools(src).
		WithExec([]string{"uv", "pip", "install", "--system", "--require-hashes", "-r", ".github/docs-requirements.txt"}).
		WithExec([]string{"zensical", "build", "--clean", "--strict"}).
		Directory("site").
		Sync(ctx)
}
