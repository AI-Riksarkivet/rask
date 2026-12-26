package main

import (
	"context"
	"fmt"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

// The Argo CD release the lane installs, and the checksum of its core-install.yaml: the controllers without the API
// server, the UI or Dex.
const (
	argoCDVersion        = "v3.6.7"
	argoCDManifestSHA256 = "4ef58c3726ada9932de025ac6891cf473e2aefacfbf4d70b63a44f287947094f"
)

// argoCDManifestPath is where the lane's container holds the manifest; scripts/gitops_from_empty.sh reads it as
// ARGOCD_MANIFEST.
const argoCDManifestPath = "/argocd/core-install.yaml"

// ecrLibrary is ECR Public's copy of Docker Hub's official library, which Argo CD's manifest names its redis from.
const ecrLibrary = "public.ecr.aws/docker/library/"

// GitopsFromEmpty has Argo CD install rask on an empty k3s with the development fixtures, from this tree's packaged chart
// and images, until every workload is Ready. It then changes one input (scripts/gitops_from_empty.sh's CHANGE) and
// checks that the next automated sync applies it. A failed lane returns its diagnostics in the error.
func (m *Rask) GitopsFromEmpty(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", "chart/charts", "deploy/fixtures/*/chart/charts"]
	// +defaultPath="/"
	src *dagger.Directory,
) (string, error) {
	run := time.Now().UTC().Format(time.RFC3339Nano)
	registry, err := sessionRegistry(ctx, run)
	if err != nil {
		return "", err
	}

	tool := withRenderableChart(m.base(src))
	if err := m.pushSourceImages(ctx, src, tool, registry); err != nil {
		return "", err
	}
	tool = withArgoCDManifest(tool.WithExec([]string{"apt-get", "install", "-y", "--no-install-recommends", "jq", "curl"}))
	if err := mirrorArgoCDImages(ctx, registry, tool.File(argoCDManifestPath)); err != nil {
		return "", err
	}

	kubeconfig := dag.CacheVolume("rask-gitops-from-empty-kubeconfig-" + run)
	cluster := installer(tool, emptyCluster(registry, kubeconfig, run, withMetrics), kubeconfig, run)
	return runScript(ctx, cluster, "scripts/gitops_from_empty.sh", "rask from git under Argo CD")
}

// withArgoCDManifest downloads Argo CD's manifest into tool, which has curl. It asks again for about a minute while GitHub
// does not serve it, and fails on a file that is not the one pinned.
func withArgoCDManifest(tool *dagger.Container) *dagger.Container {
	return tool.
		WithExec([]string{
			"curl", "--fail", "--silent", "--show-error", "--location", "--create-dirs", "--retry", "6", "--retry-all-errors",
			"--output", argoCDManifestPath,
			"https://raw.githubusercontent.com/argoproj/argo-cd/" + argoCDVersion + "/manifests/core-install.yaml",
		}).
		WithExec([]string{"sha256sum", "--check"}, dagger.ContainerWithExecOpts{Stdin: argoCDManifestSHA256 + "  " + argoCDManifestPath + "\n"}).
		WithEnvVariable("ARGOCD_MANIFEST", argoCDManifestPath)
}

// mirrorArgoCDImages copies the images Argo CD's manifest names under ecrLibrary from Docker Hub into the session
// registry, at the path the cluster's mirror of public.ecr.aws asks for (k3sRegistries). ECR Public throttles anonymous
// pulls from a CI runner's shared address, which holds a pod in ImagePullBackOff past the lane's wait.
func mirrorArgoCDImages(ctx context.Context, registry *dagger.Service, coreInstall *dagger.File) error {
	manifest, err := coreInstall.Contents(ctx)
	if err != nil {
		return fmt.Errorf("reading Argo CD %s's manifest: %w", argoCDVersion, err)
	}
	names := ecrLibraryImages(manifest)
	if len(names) == 0 {
		return nil
	}
	// crane's image runs as a non-root user, and a mounted archive is root's.
	pusher := dag.Container().From(craneImage).WithUser("0").WithServiceBinding("rask-registry", registry)
	for _, name := range names {
		archive := "/images/" + strings.NewReplacer(":", "_", "/", "_").Replace(name) + ".tar"
		pusher = pusher.
			WithMountedFile(archive, dag.Container().From("docker.io/library/"+name).AsTarball()).
			WithExec([]string{"push", "--insecure", archive, "rask-registry:5000/docker/library/" + name}, dagger.ContainerWithExecOpts{UseEntrypoint: true})
	}
	if _, err := pusher.Sync(ctx); err != nil {
		return fmt.Errorf("copying Argo CD's images into the session registry: %w", err)
	}
	return nil
}

// ecrLibraryImages lists, once each, the `<name>:<tag>` of every image `manifest` names under ecrLibrary.
func ecrLibraryImages(manifest string) []string {
	seen := map[string]bool{}
	var names []string
	for _, line := range strings.Split(manifest, "\n") {
		field := strings.TrimSpace(line)
		if !strings.HasPrefix(field, "image:") {
			continue
		}
		ref := strings.Trim(strings.TrimSpace(strings.TrimPrefix(field, "image:")), `"'`)
		name, ok := strings.CutPrefix(ref, ecrLibrary)
		if ok && !seen[name] {
			seen[name] = true
			names = append(names, name)
		}
	}
	return names
}
