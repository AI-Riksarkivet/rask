// Supply-chain scanning: the DEPENDENCIES we pull in, as opposed to the code we write.
//
// The gates in checks.go judge rask's own source (ruff, ty). Nothing judged the ~145 Python packages
// and the JS graph underneath it, and nothing judged the base layers the .docker/* images sit on. These
// functions close that, split by what each tool is actually best at rather than by running two scanners
// over the same ground:
//
//	dagger call audit                       osv-scanner over EVERY lockfile in the workspace
//	dagger call scan-config                 trivy misconfig over .docker/ and the chart's production render, secrets repo-wide
//	dagger call scan-secrets                trufflehog over the full GIT HISTORY
//	dagger call scan-image --name=frontend  trivy over the image dagger call image just built
//
// ── Why two tools and not one ───────────────────────────────────────────────────────────────────
// OSV-Scanner reads `uv.lock` and `bun.lock` natively, which is the whole ballgame here. The recursion
// is deliberately NOT narrowed to the workspace roots: a lockfile anywhere in the tree is scanned, so one added
// later is covered with no edit here. The lockfiles today are `uv.lock` (the lakehouse), `frontend/bun.lock` (the
// console and its packages) and the Dagger module's own `.dagger/go.mod`.
//
// Trivy is NOT here for a second opinion on those packages. It covers the two layers OSV does not reach
// at all: the OS packages baked into the trixie/bun BASE images (Debian CVEs never appear in a lockfile),
// and misconfiguration + secret detection across the dockerfiles and the Helm chart.
//
// ── Why the image scan is not a per-PR gate ─────────────────────────────────────────────────────
// It cannot be cheap: scanning an image means BUILDING it (a web image measured ~90 s).
// `audit` and `scan-config` need no build at all and run in seconds, so those two are the PR gates and
// the image scan belongs on a schedule. Wiring the expensive one into the PR path is how a security gate
// becomes the thing everybody skips.
//
// No credentials anywhere in this file. Both scanners are ordinary containers reading public advisory
// data over HTTPS — there is no API key, no LLM, and nothing to put in GitHub Actions secrets.
package main

import (
	"context"
	"fmt"
	"strings"

	"dagger/rask/internal/dagger"
)

// Pinned, not floating. A scanner that silently changes version between a developer's run and CI's run
// produces findings nobody can reproduce, which is the same class of bug as an unpinned toolchain — see
// ci.yml pinning the Dagger CLI to the module's engineVersion.
//
// NOTE the tag conventions differ and neither is a typo: osv-scanner publishes `v2.4.0`, trivy `0.73.0`.
const (
	OsvScannerImage = "ghcr.io/google/osv-scanner:v2.4.0"
	TrivyImage      = "ghcr.io/aquasecurity/trivy:0.73.0"
	TruffleHogImage = "ghcr.io/trufflesecurity/trufflehog:3.96.0"
	// Detectors whose verification cannot tell a credential from an ordinary identifier, so a
	// "verified" hit from them measures this repo's vocabulary rather than its secrets. ONE
	// constant because both passes must exclude the same set — a report that differs from the
	// gate is how a finding gets seen and not acted on, or acted on and never seen.
	ExcludedDetectors = "Lob"
)

// The `+ignore` set repeated on the source-scanning functions below is images.go's, and it is
// load-bearing for the same two reasons documented there: it keeps the host snapshot small, and it
// shrinks the window in which a second writer (another agent session, a watcher, a Playwright run)
// mutates a file mid-sync and aborts the call with `size changed … during sync`.
//
// It also fixes a scanner-specific failure: `node_modules` and `.venv` hold thousands of nested
// manifests, and a recursive scan that descends into them reports the same advisory dozens of times
// while taking minutes. The lockfiles are the source of truth; the installed trees are derived. The set
// is spelled out per-function because `+ignore` is a Dagger pragma read from the comment text — a Go
// variable cannot be substituted into it.
//
// THE GLOBS ARE `**/.venv`, NOT `.venv`, and that is not tidiness. A bare `.venv` matches at the ROOT
// ONLY, so the first run of scan-config walked straight into `runners/htr/.venv` and reported three
// CRITICAL/HIGH "leaked secrets" — moto's bundled test-fixture CA key, its cert key, and an example AWS
// access key baked into an ec2 model module. Vendored test fixtures in a sealed runner's virtualenv,
// every one of them, and exactly the sort of false positive that gets a security gate switched off in
// its first week. images.go carries the same bare `.venv` in its build-context excludes; whether that
// matters for a build context is a separate question from whether it matters for a scanner, and it has
// not been changed here.
//
// `.claude/worktrees` is another checkout of this repository (an agent's git worktree, gitignored), at another branch
// whose own CI scans it: a CI checkout has none, so leaving it in made a local run fail on findings CI cannot see
// (measured 2026-11-12: a CRITICAL in a stale copy of this file on `chore/dagger-1.0-beta`).

// validSeverities is the trivy severity vocabulary, and checking against it is not ceremony.
// ScanConfig has to run its three scans as ONE `sh -c` line (see there for why), which means the
// caller's `severity` string reaches a shell. Unvalidated, `--severity 'HIGH; some-other-command'`
// executes inside the scanner container. The blast radius is one throwaway container with no
// credentials in it, so this is not a vulnerability — but a security gate that interpolates unchecked
// input into a shell is not a security gate anybody should trust, and the fix costs four lines.
var validSeverities = map[string]bool{
	"UNKNOWN": true, "LOW": true, "MEDIUM": true, "HIGH": true, "CRITICAL": true,
}

// checkSeverity rejects anything outside trivy's own vocabulary. Unexported = shared helper.
func checkSeverity(severity string) error {
	for _, s := range strings.Split(severity, ",") {
		if !validSeverities[strings.TrimSpace(s)] {
			return fmt.Errorf(
				"invalid severity %q: expected a comma-separated subset of UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL",
				s,
			)
		}
	}
	return nil
}

// trivyBase is trivy with its vulnerability DB on a cache volume. Unexported = shared helper.
//
// The DB mount is not an optimization detail. Without it every invocation re-pulls the full advisory
// database from ghcr, which is both slow and rate-limited — and a rate-limited pull FAILS the scan
// rather than degrading it, so an uncached trivy gate goes red for reasons that have nothing to do with
// the code under test.
func (m *Rask) trivyBase() *dagger.Container {
	return dag.Container().
		From(TrivyImage).
		WithMountedCache("/root/.cache/trivy", dag.CacheVolume("rask-trivy-cache"))
}

// Audit scans every lockfile in the workspace against the OSV database (the CI supply-chain gate).
//
// Exit code 1 means "vulnerabilities found" and fails the call — that IS the gate. Note there is NO
// severity threshold to soften it with: osv-scanner exposes `--config` and `--licenses`, and nothing
// resembling --fail-on-severity, so ANY finding at ANY severity is fatal.
//
// What cannot move yet is recorded in `osv-scanner.toml` at the repo root, each entry with its reason and the date it
// is judged again, and named with `--config` so the one record covers every lockfile wherever it sits ([[XC-202]]): the
// gate blocks on any advisory it does not name, and a suppression is a recorded decision with an expiry instead of a
// deleted CI job.
//
// Go call analysis is off, so every advisory against a module in .dagger/go.mod counts whether or not its code is
// reached. Call analysis loads the module's packages, and those import the bindings `dagger develop` generates, which
// are gitignored: on a checkout without them govulncheck cannot load the packages and osv-scanner exits 127 after
// finding nothing (measured 2026-11-12 in CI's supply-chain-audit and reproduced here with the bindings moved aside).
func (m *Rask) Audit(
	ctx context.Context,
	// +ignore=["**/.venv", "**/node_modules", ".git", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", "**/test-results", "**/playwright-report", "**/coverage",
	//          "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", ".claude/worktrees"]
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	return dag.Container().
		From(OsvScannerImage).
		WithMountedDirectory("/src", src).
		WithWorkdir("/src").
		WithExec([]string{"/osv-scanner", "scan", "source", "--config", "/src/osv-scanner.toml", "--no-call-analysis=go", "--recursive", "/src"}).
		Stdout(ctx)
}

// ScanConfig runs trivy's misconfiguration scanner over the dockerfiles and the chart's production render, and its
// secret scanner over the tree.
//
// The chart is scanned as it RENDERS on a real deployment (scripts/prod_render_check.sh's render, `RENDER_ONLY`), not
// as a directory: trivy's helm scanner renders `chart/` with no values and no `--api-versions`, which the chart's
// prerequisite guards refuse, so it skipped the chart with a warning naming the refused prerequisite and passed
// (measured 2026-11-12, trivy 0.73.0). Scoped to these three deliberately: `trivy config` on the whole repo also
// parses every test fixture, and the resulting noise buries the findings that matter. Needs no
// image build, so it belongs in the fast PR gate next to Audit.
func (m *Rask) ScanConfig(
	ctx context.Context,
	// +ignore=["**/.venv", "**/node_modules", ".git", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", "**/test-results", "**/playwright-report", "**/coverage",
	//          "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", ".claude/worktrees"]
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// Severities that FAIL the gate. Lower ones are still printed, just not fatal.
	// +optional
	// +default="HIGH,CRITICAL"
	severity string,
) (string, error) {
	if err := checkSeverity(severity); err != nil {
		return "", err
	}
	production := m.chartsBase(src).
		WithExec([]string{"make", "k3s-deps"}).
		WithExec([]string{"bash", "-c", "mkdir -p /render && RENDER_ONLY=/render/production.yaml bash scripts/prod_render_check.sh"}).
		File("/render/production.yaml")
	return m.trivyBase().
		WithMountedDirectory("/src", src).
		WithMountedFile("/render/production.yaml", production).
		WithWorkdir("/src").
		// THREE scans, ONE exit code, and the `|| rc=1` is the whole reason this is a shell line
		// instead of three chained WithExecs. A failing WithExec aborts the chain, so the obvious
		// version reports `.docker` and then never runs `chart` or the secret scan at all — the first
		// finding hides every later one, and a triage pass needs two more round-trips to see the rest.
		//
		// ONE directory per `trivy config` invocation: it takes a single DIR argument and answers a
		// second one by printing its help and exiting 1, which looks exactly like a scan failure.
		WithExec([]string{"sh", "-c", fmt.Sprintf(
			"rc=0; "+
				"trivy config --exit-code 1 --severity %[1]s .docker || rc=1; "+
				"trivy config --exit-code 1 --severity %[1]s /render || rc=1; "+
				"trivy fs --scanners secret --exit-code 1 --severity %[1]s /src || rc=1; "+
				"exit $rc",
			severity,
		)}).
		Stdout(ctx)
}

// ScanSecrets runs trufflehog over the repository's FULL GIT HISTORY.
//
// ── Why this exists when ScanConfig already detects secrets ──
// Trivy's secret scanner reads the WORKING TREE. A credential that was committed and later deleted is
// invisible to it — and that is precisely the leak that matters, because rask is a public repo: once a
// secret is in a pushed object it is public whether or not a later commit removed the file. Every gate
// in this file was blind to that until this function existed.
//
// ── Why trufflehog and not gitleaks ──
// Both were run over this repo's history on 2026-08-05, and the comparison is the argument:
//
//	gitleaks 8.30.1    17 findings   no verification   → all 17 triaged BY HAND
//	trufflehog 3.96.0  19 findings   0 VERIFIED        → triaged automatically
//
// They overlap on almost nothing — gitleaks matched generic-api-key/curl-auth-user patterns, trufflehog
// matched 17 Postgres DSNs and 2 Stripe keys. Neither is a superset, so this is not "the better tool",
// it is the tool with the property that makes a secrets gate survivable: trufflehog CALLS THE PROVIDER
// to ask whether the credential actually works. A Stripe-shaped live key in a deleted test harness looks
// alarming in a grep and is confirmed dead by an API call.
//
// ── Why the gate is --results=verified ──
// 36 pattern matches across both tools, ZERO live credentials. A gate that failed on pattern matches
// would have been red on arrival with a 100% false-positive rate, which is how the audit and
// scan-config legs ended up report-only. Verified-only inverts that: it stays green until someone
// commits a key that genuinely works, and then it is not a suggestion. Nothing to baseline, nothing to
// suppress, no continue-on-error — so unlike the other two legs this one lands BLOCKING.
//
// ── And why "verified" is only as good as the provider that answers ──
// Verification is an API call, so a provider that accepts ANY string of its key shape turns every
// match into a "verified" credential. Measured 2026-09-24 on this repo's history: the gating pass
// returned 620 findings and ALL 620 were Lob — whose test keys are `test_`-prefixed, which is the
// name of every pytest function ever written here. Raw results included pytest function names. Not
// one was a credential, and the gate had failed every run since it landed on 2026-08-05: fifty days
// of a red build that gated nothing and taught everyone to look past it. The 24 Postgres and 3
// Stripe matches in the same scan stayed UNVERIFIED, which is the mechanism working — those
// hostnames answer nobody.
//
// So a detector is excluded when its verification carries no information, and excluded from BOTH
// passes: leaving it in the report-only pass buries the findings a reviewer needs under hundreds it
// must ignore. The list is narrow and each entry earns its place by measurement, never by being noisy.
//
// The unverified findings are still PRINTED (the first pass below) so a reviewer can see them; they
// just do not fail the build. Pass --fail-on-unverified=true to gate on those too.
//
// NOTE the +ignore list here deliberately KEEPS `.git` — the other functions strip it, and with it
// stripped this function has nothing to scan.
func (m *Rask) ScanSecrets(
	ctx context.Context,
	// +ignore=["**/.venv", "**/node_modules", "**/.svelte-kit", "**/.turbo", ".localbin",
	//          "**/test-results", "**/playwright-report", "**/coverage", "**/storybook-static",
	//          "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache"]
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// Also fail on UNVERIFIED pattern matches. Measured at 36 findings / 0 live, so expect noise.
	// +optional
	// +default=false
	failOnUnverified bool,
) (string, error) {
	gate := "verified"
	if failOnUnverified {
		gate = "verified,unknown,unverified"
	}
	return dag.Container().
		From(TruffleHogImage).
		WithMountedDirectory("/src", src).
		WithWorkdir("/src").
		// Two passes, and the `|| true` on the first is the point: it REPORTS (including unverified,
		// for a human) without deciding anything. The second pass is the only one that can fail the
		// build. One pass with --fail could not do both — it would either hide the unverified findings
		// or gate on them.
		//
		// `--no-update` because a scanner that phones home for a new version mid-gate can fail the
		// build for a reason that has nothing to do with the repo.
		WithExec([]string{"sh", "-c", fmt.Sprintf(
			"echo '=== all findings (verified + unverified) — REPORT ONLY ==='; "+
				"trufflehog git file:///src --no-update --exclude-detectors=%[2]s --results=verified,unknown,unverified || true; "+
				"echo '=== gate: %[1]s — a hit here FAILS the build ==='; "+
				"trufflehog git file:///src --no-update --exclude-detectors=%[2]s --results=%[1]s --fail",
			gate, ExcludedDetectors,
		)}).
		Stdout(ctx)
}

// scanContainer is the shared image-scan body: hand trivy the built container as a tarball.
//
// `--input` on a tarball is what makes this work with NO docker daemon — Dagger materializes the image
// it just built straight into the scanner's filesystem, so the artefact under test is byte-identical to
// the one `dagger call image … publish` would push. Nothing is exported to the host and no registry is
// involved. Unexported = shared helper.
func (m *Rask) scanContainer(
	ctx context.Context,
	img *dagger.Container,
	severity string,
	ignoreUnfixed bool,
) (string, error) {
	args := []string{
		"trivy", "image", "--input", "/img.tar", "--exit-code", "1", "--severity", severity,
	}
	// Default ON, and this is a considered default rather than a way to make the number smaller. A
	// Debian base carries a long tail of CVEs with no fixed version available in ANY release — they
	// cannot be actioned by bumping a pin or rebuilding, so a gate that fails on them is permanently
	// red and teaches everyone to ignore it. Pass --ignore-unfixed=false for the full audit picture.
	if ignoreUnfixed {
		args = append(args, "--ignore-unfixed")
	}
	return m.trivyBase().
		WithMountedFile("/img.tar", img.AsTarball()).
		WithExec(args).
		Stdout(ctx)
}

// ScanImage builds a deployable from .docker/<name>.dockerfile and scans that exact image.
//
// `name` is the dockerfile stem, identical to `dagger call image --name=…`: rest-catalog, frontend, …
func (m *Rask) ScanImage(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// Dockerfile stem under .docker/.
	name string,
	// Severities that FAIL the gate: UNKNOWN is how trivy rates a Debian LTS advisory (releaseScanSeverity).
	// +optional
	// +default="UNKNOWN,HIGH,CRITICAL"
	severity string,
	// Skip CVEs with no fix available upstream.
	// +optional
	// +default=true
	ignoreUnfixed bool,
) (string, error) {
	if name == "" {
		return "", fmt.Errorf("scan-image: --name is required (the .docker/<stem>.dockerfile stem)")
	}
	return m.scanContainer(ctx, m.Image(src, name, "", "", "", nil, ""), severity, ignoreUnfixed)
}

// sbomContainer emits a CycloneDX SBOM for an already-built image, reusing the tarball seam
// `scanContainer` uses so the SBOM describes the EXACT bytes that were scanned and published.
//
// AN SBOM IS AN INVENTORY: useful the moment a CVE lands and somebody has to answer "which images carry
// this package", and trivy already has the image mounted to answer it. A release attests each platform's
// SBOM to that platform's manifest, signed as the release's images are (release.go, [[XC-202]]), so the
// inventory a client reads is the one the release made.
//
// CycloneDX rather than SPDX: trivy emits both, and CycloneDX is what the scanners downstream of a
// registry consume. One format, chosen once, beats a flag nobody sets.
func (m *Rask) sbomContainer(img *dagger.Container, name string) *dagger.File {
	// MOUNTED UNDER THE IMAGE'S OWN NAME, not `/img.tar` as the scanner does. trivy takes the scan
	// TARGET as `metadata.component.name`, so a tarball called `img.tar` produces an SBOM that does
	// not say which image it describes — fine for a gate that only reports pass/fail, useless for an
	// inventory somebody files and comes back to when a CVE lands. Verified: the emitted document
	// carries this path.
	tar := "/" + name + ".tar"
	return m.trivyBase().
		WithMountedFile(tar, img.AsTarball()).
		WithExec([]string{
			"trivy", "image", "--input", tar,
			"--format", "cyclonedx", "--output", "/sbom.cdx.json",
			// The SBOM is an inventory, never a gate: a non-zero exit here would make producing the
			// artefact depend on the image being clean, which is exactly backwards — the image you
			// most need an inventory for is the one with findings.
			"--exit-code", "0",
		}).
		File("/sbom.cdx.json")
}

// Sbom builds a deployable from .docker/<name>.dockerfile and emits its CycloneDX SBOM.
//
//	dagger call sbom --name=rest-catalog export --path=./sbom-rest-catalog.cdx.json
func (m *Rask) Sbom(
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// Dockerfile stem under .docker/, identical to `dagger call image --name=…`.
	name string,
) (*dagger.File, error) {
	if name == "" {
		return nil, fmt.Errorf("sbom: --name is required (the .docker/<stem>.dockerfile stem)")
	}
	return m.sbomContainer(m.Image(src, name, "", "", "", nil, ""), name), nil
}
