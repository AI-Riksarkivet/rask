package main

import (
	"fmt"
	"strings"

	"dagger/rask/internal/dagger"
)

// provenance turns the OCI label values into build args, leaving out the empty ones so the dockerfile's default applies.
// The caller supplies the date: a timestamp taken here would change on every call and defeat the layer cache.
func provenance(buildDate, vcsRef, version string) []dagger.BuildArg {
	out := []dagger.BuildArg{}
	for _, a := range []dagger.BuildArg{
		{Name: "BUILD_DATE", Value: buildDate},
		{Name: "VCS_REF", Value: vcsRef},
		{Name: "VERSION", Value: version},
	} {
		if a.Value != "" {
			out = append(out, a)
		}
	}
	return out
}

// extraArgs parses KEY=VALUE strings into build args and ignores one with no "=".
func extraArgs(kv []string) []dagger.BuildArg {
	out := []dagger.BuildArg{}
	for _, s := range kv {
		if i := strings.Index(s, "="); i > 0 {
			out = append(out, dagger.BuildArg{Name: s[:i], Value: s[i+1:]})
		}
	}
	return out
}

// Image builds a deployable from its dockerfile under .docker/: rest-catalog, frontend (the console), operator or
// bus-signer.
//
//	dagger call image --name=rest-catalog publish --address=172.17.0.1:5000/lance-rest-catalog:dev
//
// Dagger speaks HTTPS to a registry, so publishing to the plain-HTTP development registry needs the engine
// `make dagger-engine` starts. Address that registry by the bridge gateway: `localhost` is the engine's own container.
//
// The ignore list also keeps out files that change while Dagger reads the source, such as a test run's output, since one
// that does aborts the build with "failed to sync: conflict".
func (m *Rask) Image(
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache"]
	// +defaultPath="/"
	src *dagger.Directory,
	// Dockerfile stem under .docker/.
	name string,
	// +optional
	buildDate string,
	// +optional
	vcsRef string,
	// +optional
	version string,
	// Extra build args as KEY=VALUE.
	// +optional
	buildArg []string,
	// The platform to build for (linux/amd64, linux/arm64); the engine's own by default.
	// +optional
	platform dagger.Platform,
) *dagger.Container {
	args := provenance(buildDate, vcsRef, version)
	args = append(args, extraArgs(buildArg)...)
	return src.DockerBuild(dagger.DirectoryDockerBuildOpts{
		Dockerfile: fmt.Sprintf(".docker/%s.dockerfile", name),
		BuildArgs:  args,
		Platform:   platform,
	})
}
