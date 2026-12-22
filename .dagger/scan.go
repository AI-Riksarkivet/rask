package main

import (
	"context"
	"fmt"
	"strings"

	"dagger/rask/internal/dagger"
)

const (
	OsvScannerImage = "ghcr.io/google/osv-scanner:v2.4.0"
	TrivyImage      = "ghcr.io/aquasecurity/trivy:0.73.0@sha256:7cced7cae583819fc7806d4cbc0dbbc7cad18b99f7d3e235192e6da8c091045c"
	TruffleHogImage = "ghcr.io/trufflesecurity/trufflehog:3.96.0"
	// ExcludedDetectors are the trufflehog detectors whose "verified" means nothing: Lob's test keys start with `test_`,
	// and it verifies this repository's pytest function names as live keys.
	ExcludedDetectors = "Lob"
)

// The scans leave out installed trees such as `.venv` and `node_modules`: a scanner reports their bundled test keys as
// leaked secrets. A bare `.venv` would match at the root only. `.claude/worktrees` holds other checkouts of this repository.

// validSeverities are trivy's severities. ScanConfig puts the caller's value into a shell line, so it is checked first.
var validSeverities = map[string]bool{
	"UNKNOWN": true, "LOW": true, "MEDIUM": true, "HIGH": true, "CRITICAL": true,
}

// checkSeverity refuses a comma-separated list that names anything but trivy's severities.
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

// trivyBase is trivy with its advisory database on a cache volume: ghcr rate-limits the download, and a refused download
// fails the scan.
func (m *Rask) trivyBase() *dagger.Container {
	return dag.Container().
		From(TrivyImage).
		WithMountedCache("/root/.cache/trivy", dag.CacheVolume("rask-trivy-cache"))
}

// Audit scans every lockfile in the tree against the OSV database and fails on any advisory, whatever its severity, that
// osv-scanner.toml does not name.
//
// Go call analysis is off: it loads the packages of .dagger, which import bindings `dagger develop` generates and git
// ignores, and without them osv-scanner exits 127.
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
// The chart is scanned as a render, because trivy (0.73) renders `chart/` with no values, which the chart refuses, and
// then skips it with a warning and passes.
func (m *Rask) ScanConfig(
	ctx context.Context,
	// +ignore=["**/.venv", "**/node_modules", ".git", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", "**/test-results", "**/playwright-report", "**/coverage",
	//          "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", ".claude/worktrees"]
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// The severities reported, any of which fails the gate.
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
		// One shell line, so a finding in the first scan does not stop the others. `trivy config` takes one directory: given
		// two, it prints its help and exits 1.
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

// ScanSecrets runs trufflehog over the whole git history, so it finds a credential that a later commit deleted, which
// ScanConfig's scan of the working tree does not. It fails on a credential whose provider answers that it works, and only
// prints the other matches.
//
// The ignore list keeps `.git`, which is what this scans.
func (m *Rask) ScanSecrets(
	ctx context.Context,
	// +ignore=["**/.venv", "**/node_modules", "**/.svelte-kit", "**/.turbo", ".localbin",
	//          "**/test-results", "**/playwright-report", "**/coverage", "**/storybook-static",
	//          "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache"]
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// Also fail on unverified matches, most of which are no credentials.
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
		// The first pass prints every match and the second is the gate.
		WithExec([]string{"sh", "-c", fmt.Sprintf(
			"echo '=== all findings (verified + unverified) — REPORT ONLY ==='; "+
				"trufflehog git file:///src --no-update --exclude-detectors=%[2]s --results=verified,unknown,unverified || true; "+
				"echo '=== gate: %[1]s — a hit here FAILS the build ==='; "+
				"trufflehog git file:///src --no-update --exclude-detectors=%[2]s --results=%[1]s --fail",
			gate, ExcludedDetectors,
		)}).
		Stdout(ctx)
}

// scanContainer runs trivy over `img` and fails on a finding of `severity`. `ignoreUnfixed` leaves out advisories with no
// fixed release, of which a Debian base always has some and no rebuild removes any.
func (m *Rask) scanContainer(
	ctx context.Context,
	img *dagger.Container,
	severity string,
	ignoreUnfixed bool,
) (string, error) {
	args := []string{
		"trivy", "image", "--input", "/img.tar", "--exit-code", "1", "--severity", severity,
	}
	if ignoreUnfixed {
		args = append(args, "--ignore-unfixed")
	}
	return m.trivyBase().
		WithMountedFile("/img.tar", img.AsTarball()).
		WithExec(args).
		Stdout(ctx)
}

// ScanImage builds a deployable from .docker/<name>.dockerfile and scans the image with trivy.
func (m *Rask) ScanImage(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// Dockerfile stem under .docker/.
	name string,
	// The severities that fail the scan. Trivy rates a Debian LTS advisory UNKNOWN.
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

// sbomContainer is the CycloneDX SBOM of a built image.
func (m *Rask) sbomContainer(img *dagger.Container, name string) *dagger.File {
	// trivy writes the tarball's path into the SBOM as the name of what it describes.
	tar := "/" + name + ".tar"
	return m.trivyBase().
		WithMountedFile(tar, img.AsTarball()).
		WithExec([]string{
			"trivy", "image", "--input", tar,
			"--format", "cyclonedx", "--output", "/sbom.cdx.json",
			// An image with findings gets its SBOM too.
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
	// Dockerfile stem under .docker/.
	name string,
) (*dagger.File, error) {
	if name == "" {
		return nil, fmt.Errorf("sbom: --name is required (the .docker/<stem>.dockerfile stem)")
	}
	return m.sbomContainer(m.Image(src, name, "", "", "", nil, ""), name), nil
}
