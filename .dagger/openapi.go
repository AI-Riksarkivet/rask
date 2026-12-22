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

// Openapi fails where a published contract is stale: the committed spec against what the app serves, the console's
// generated API types against the spec (`make openapi` refreshes both), or the audit record's schema against its models
// (`make audit-schema`).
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
		WithExec([]string{"cp", "docs/audit-records.schema.json", "/tmp/audit.orig.json"}).
		WithExec([]string{"uv", "run", "--no-sync", "scripts/gen_audit_schema.py"}).
		WithExec([]string{"diff", "-u", "/tmp/audit.orig.json", "docs/audit-records.schema.json"}).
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
