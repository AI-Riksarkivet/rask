package main

import (
	"context"

	"dagger/rask/internal/dagger"
)

// Lint runs ruff check + format --check over the WHOLE tree — the same estate `make lint` walks — and the gates that the
// lakehouse's files name no client (scripts/lakehouse_names_no_client.py, [[XC-191]]) and that no code names a reference
// product (scripts/code_names_no_reference_product.py), that only lakehouse.governed.audit writes the compliance trail
// (scripts/one_audit_writer.py), the three repository gates named where they run, and shellcheck with pipefail over
// every shell script (scripts/shellcheck.sh). `make lint` runs each of them.
//
// It named `services tests` until 2026-08-22, which left 39,244 tracked lines outside the merge-path
// gate: packages/ (24,580 — all seven first-party libraries, including the authorization kernel),
// scripts/ (5,667 — among them the ray_*_job.py entrypoints the cluster image BAKES, so production
// code) and runners/ (8,997). `make lint` has always run `ruff check .`, so the local gate and the CI
// gate measured different estates and nothing asserted they agree — which is how a lint-clean local
// run and a lint-clean CI run could both be true of different code.
//
// `uv run --no-sync`, not `uvx`: `uvx ruff` resolves the LATEST ruff while the Makefile runs the LOCKED
// one from the root dev group. Widening the scope while keeping two ruff versions would trade one
// divergence for another, and this estate has already been bitten by exactly that — an unpinned
// `uvx ty` drifting until its pre-commit hook blocked every commit. base() already runs
// `uv sync --all-packages`, so `--no-sync` is correct and free.
func (m *Rask) Lint(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	return m.base(src).
		WithExec([]string{"uv", "run", "--no-sync", "ruff", "check", "."}).
		WithExec([]string{"uv", "run", "--no-sync", "ruff", "format", "--check", "."}).
		// The lakehouse names no client ([[XC-191]]): a lint over the files the lakehouse owns.
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/lakehouse_names_no_client.py"}).
		// The code names no reference product: a comparison with another product is research, kept in docs/ and ADRs.
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/code_names_no_reference_product.py"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/the_repository_names_no_institution.py"}).
		// No code outside the guards that keep the sidecar framework out names it ([[XC-199]], ADR 0207).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/the_lakehouse_runs_no_dapr.py"}).
		// The compliance trail has one writer: no code but lakehouse.governed.audit names the `lance.audit` logger (the
		// import and attribute half is ruff's TID251 ban).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/one_audit_writer.py"}).
		// The YAML the estate is installed from sets each key once, every Dagger function ci.yml calls has a make target
		// that calls it, and every e2e suite runs in a lane or says why none runs it.
		WithExec([]string{"uv", "run", "--no-sync", "yamllint", "--strict", "chart", "deploy", "operator/charts"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/every_ci_lane_has_a_make_target.py"}).
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/every_e2e_suite_runs_in_a_lane.py"}).
		// Every shell script judged by the shellcheck `make lint` exports from the same pin, and every one run as a program
		// setting pipefail (scripts/shellcheck.sh).
		WithFile("/usr/local/bin/shellcheck", dag.Container().From(shellcheckImage).File("/bin/shellcheck")).
		WithExec([]string{"bash", "scripts/shellcheck.sh"}).
		Stdout(ctx)
}

// shellcheckImage is the shellcheck both lint gates run: `make lint` exports its binary to .localbin (`make shellcheck`,
// which reads this line), and Lint copies the same binary into its container. The image is a static binary on scratch.
const shellcheckImage = "koalaman/shellcheck:v0.11.0@sha256:61862eba1fcf09a484ebcc6feea46f1782532571a34ed51fedf90dd25f925a8d"

// CommentGate judges the comment rule (docs/adr/0044-comments-carry-rationale-and-provenance-never-a-changelog.md) on
// exactly the lines a change adds. The rule is forward-only, so a whole-tree run would be red on prose nobody may
// change; the gate judges a diff instead. The tree a Dagger function receives carries no `.git`, so the diff is made
// where the history is (CI's checkout: the merge-base with a pull request's base, or a push's previous tip) and handed
// over as a file, `git diff --unified=0` against that base, and the gate reads each added line from this tree.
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

// Typecheck runs the ty type-checker (the CI type gate), at the version the root lock pins: the same
// `uv run --no-sync` reasoning as Lint, so the hook, `make typecheck` and CI judge with one ty.
func (m *Rask) Typecheck(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	return m.base(src).WithExec([]string{"uv", "run", "--no-sync", "ty", "check"}).Stdout(ctx)
}

// goImage is the toolchain for the Go plane's own gates, at the patch release operator/go.mod's `go` directive names,
// so the operator is formatted, vetted and tested by the toolchain its image is built with.
const goImage = "golang:1.26.12-trixie@sha256:b2c8c53becd3d01a624909c470eb30447fd04bbdd6785b24dfc6ec9842f73045"

// GoFmt is the Go plane's formatting gate, and it exists because there wasn't one.
//
// `.dagger/` implements every CI gate in this estate, and until 2026-08-22 nothing checked its own
// formatting — `gofmt -l .` reported two tracked, hand-written files unformatted (`images.go`,
// `main.go`). The Python plane has had `ruff format --check` on the merge path the whole time, so this
// was not a policy decision about Go, it was a plane nobody pointed a gate at.
//
// The narrow scope is deliberate. The broader claim this finding was filed under — "1,047 lines
// implementing every CI gate, tested by nothing" — is false and worth not re-litigating: `.dagger/go.mod`
// IS enumerated by osv-scanner (`scan.go`), and every `dagger call` compiles and type-checks the whole
// module, so a type error cannot reach main. Formatting was the one real hole.
//
// It runs in a container rather than assuming a local toolchain, which is not merely convenient: there
// is no Go on the developer PATH here, and the repository rule is absolute — every container goes
// through Dagger. A gate that needed a hand-installed toolchain would be a gate most people never run.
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
		// `gofmt -l` prints the offenders and exits 0 either way, so the exit code alone proves nothing —
		// the same shape as a piped command masking its status. Turn a non-empty list into a failure.
		WithExec([]string{"sh", "-c", `out=$(gofmt -l .); if [ -n "$out" ]; then echo "gofmt: these files are not formatted:"; echo "$out"; exit 1; fi; echo "gofmt: clean"`}).
		Stdout(ctx)
}

// GoFmtFixed returns the `.dagger` tree with gofmt applied — the write half of GoFmt.
//
// The estate's Python plane has had both halves forever (`make fmt` writes, `ruff format --check`
// gates), and a gate with no paired fixer is a gate people work around. There is no Go toolchain on
// the developer PATH here, so without this the only way to satisfy GoFmt would be to install one —
// which the repository's Dagger rule exists to make unnecessary.
//
// Usage: `dagger call go-fmt-fixed export --path=.dagger`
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
