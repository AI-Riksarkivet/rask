package main

import (
	"context"

	"dagger/rask/internal/dagger"
)

// OpenapiGenerate regenerates the committed specs from the FastAPI apps and returns `docs/`, for a machine that cannot
// install the Python workspace: `dagger call openapi-generate export --path=docs`.
func (m *Rask) OpenapiGenerate(
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) *dagger.Directory {
	return m.base(src).
		WithExec([]string{"uv", "run", "--no-sync", "scripts/gen_openapi.py"}).
		Directory("docs")
}

// Openapi fails where the committed spec is not what the app serves, or the console's generated API types are not what
// the spec generates. `make openapi` refreshes both.
func (m *Rask) Openapi(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	out, err := m.base(src).
		WithExec([]string{"cp", "docs/catalog-openapi.json", "/tmp/catalog.orig.json"}).
		WithExec([]string{"uv", "run", "--no-sync", "scripts/gen_openapi.py"}).
		WithExec([]string{"diff", "-u", "/tmp/catalog.orig.json", "docs/catalog-openapi.json"}).
		Stdout(ctx)
	if err != nil {
		return out, err
	}
	client, err := m.frontendBase(src).
		WithExec([]string{"cp", "console/src/lib/api/generated/catalog.ts", "/tmp/catalog.orig.ts"}).
		WithExec([]string{"bun", "run", "gen:types"}).
		WithExec([]string{"diff", "-u", "/tmp/catalog.orig.ts", "console/src/lib/api/generated/catalog.ts"}).
		Stdout(ctx)
	return out + client, err
}
