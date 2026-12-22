package main

import (
	"context"

	"dagger/rask/internal/dagger"
)

// Lint runs what `make lint` runs: ruff over the whole tree, the repository's own gates, yamllint and shellcheck.
//
// `uv run`, not `uvx`, which resolves the newest ruff instead of the locked one.
func (m *Rask) Lint(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	return m.base(src).
		WithExec([]string{"uv", "run", "--no-sync", "ruff", "check", "."}).
		WithExec([]string{"uv", "run", "--no-sync", "ruff", "format", "--check", "."}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/lakehouse_names_no_client.py"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/code_names_no_reference_product.py"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/the_repository_names_no_institution.py"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/the_lakehouse_runs_no_dapr.py"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/one_audit_writer.py"}).
		WithExec([]string{"uv", "run", "--no-sync", "yamllint", "--strict", "chart", "deploy", "operator/charts"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/every_ci_lane_has_a_make_target.py"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/every_e2e_suite_runs_in_a_lane.py"}).
		WithFile("/usr/local/bin/shellcheck", dag.Container().From(shellcheckImage).File("/bin/shellcheck")).
		WithExec([]string{"bash", "scripts/shellcheck.sh"}).
		Stdout(ctx)
}

// shellcheckImage is the shellcheck both lint gates run. `make shellcheck` reads the pin off this line with sed.
const shellcheckImage = "koalaman/shellcheck:v0.11.0@sha256:61862eba1fcf09a484ebcc6feea46f1782532571a34ed51fedf90dd25f925a8d"

// CommentGate checks the comments on the lines a change adds (scripts/comment_history_gate.py). The caller makes the
// diff, because a tree handed to a Dagger function carries no `.git`.
func (m *Rask) CommentGate(
	ctx context.Context,
	// The change set: `git diff --unified=0 --no-color --no-ext-diff --src-prefix=a/ --dst-prefix=b/ <base>`.
	changes *dagger.File,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	return m.base(src).
		WithFile("/tmp/changes.diff", changes).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/comment_history_gate.py", "--diff", "/tmp/changes.diff"}).
		Stdout(ctx)
}

// Typecheck runs the ty type-checker at the version uv.lock pins.
func (m *Rask) Typecheck(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	return m.base(src).WithExec([]string{"uv", "run", "--no-sync", "ty", "check"}).Stdout(ctx)
}

// goImage is the Go toolchain of the gates, at the release operator/go.mod's `go` directive names.
const goImage = "golang:1.26.12-trixie@sha256:b2c8c53becd3d01a624909c470eb30447fd04bbdd6785b24dfc6ec9842f73045"

// GoFmt fails where a file of `.dagger` is not gofmt-formatted; GoFmtFixed formats them.
func (m *Rask) GoFmt(
	ctx context.Context,
	// +defaultPath="/.dagger"
	// +optional
	src *dagger.Directory,
) (string, error) {
	return dag.Container().
		From(goImage).
		WithDirectory("/src", src).
		WithWorkdir("/src").
		// `gofmt -l` lists the files and exits 0 either way.
		WithExec([]string{"sh", "-c", `out=$(gofmt -l .); if [ -n "$out" ]; then echo "gofmt: these files are not formatted:"; echo "$out"; exit 1; fi; echo "gofmt: clean"`}).
		Stdout(ctx)
}

// GoFmtFixed returns the `.dagger` tree with gofmt applied: `dagger call go-fmt-fixed export --path=.dagger`.
func (m *Rask) GoFmtFixed(
	// +defaultPath="/.dagger"
	// +optional
	src *dagger.Directory,
) *dagger.Directory {
	return dag.Container().
		From(goImage).
		WithDirectory("/src", src).
		WithWorkdir("/src").
		WithExec([]string{"gofmt", "-w", "."}).
		Directory("/src")
}
