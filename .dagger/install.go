package main

import (
	"context"
	"fmt"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

const (
	k3sImage       = "rancher/k3s:v1.31.2-k3s1"
	registryImage  = "registry:2.8.3"
	craneImage     = "gcr.io/go-containerregistry/crane:v0.20.3@sha256:fc86bcad43a000c2a1ca926a1e167db26c053cebc3fa5d14285c72773fb8c11d"
	kubectlVersion = "v1.31.2"
)

// kubectlSHA256 is the digest of kubectlVersion's binary per architecture, from dl.k8s.io's `kubectl.sha256` files.
var kubectlSHA256 = map[string]string{
	"amd64": "399e9d1995da80b64d2ef3606c1a239018660d8b35209fba3f7b0bc11c631c68",
	"arm64": "bb9fd6e5a92c2e2378954a2f1a8b4ccb2e8ba5a3635f870c3f306a53b359f971",
}

// k3sEntrypoint moves the container's processes out of the root cgroup before k3s starts. Under cgroup v2 the kubelet
// cannot otherwise enable the controllers its pods need. Taken from moby's hack/dind (Apache 2.0).
const k3sEntrypoint = `#!/bin/sh
set -eu
if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
  mkdir -p /sys/fs/cgroup/init
  xargs -rn1 < /sys/fs/cgroup/cgroup.procs > /sys/fs/cgroup/init/cgroup.procs || :
  sed -e 's/ / +/g' -e 's/^/+/' < /sys/fs/cgroup/cgroup.controllers > /sys/fs/cgroup/cgroup.subtree_control
fi
exec "$@"
`

// k3sRegistries sends pulls from Docker Hub and ECR Public through the session's registry first. A Docker Hub image it
// lacks comes from Google's public cache, because Docker Hub refuses anonymous pulls past a limit per address (429) and a
// CI runner shares its address; any other comes from its own registry. rask's images render as a bare `<component>:<tag>`
// (image.localImages), which containerd reads as docker.io/library/<component>, so the lanes push them under library/.
const k3sRegistries = `mirrors:
  docker.io:
    endpoint:
      - "http://rask-registry:5000"
      - "https://mirror.gcr.io"
  public.ecr.aws:
    endpoint:
      - "http://rask-registry:5000"
`

// InstallFromEmpty installs rask on an empty k3s: the prerequisites from deploy/fixtures, then the product chart, until
// every workload is Ready (scripts/install_from_empty.sh). The bus runs in operator mode with its signer, as `make k3s-up`
// installs it. The images are built from this source. A failed install returns its diagnostics in the error.
func (m *Rask) InstallFromEmpty(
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
	signer := sessionImage{ref: "bus-signer:dev", image: m.Image(src, "bus-signer", "", "", "", nil, "").AsTarball()}
	if err := pushImages(ctx, registry, []sessionImage{signer}); err != nil {
		return "", err
	}

	kubeconfig := dag.CacheVolume("rask-install-from-empty-kubeconfig-" + run)
	cluster := installer(tool, emptyCluster(registry, kubeconfig, run, withoutMetrics), kubeconfig, run).
		WithEnvVariable("BUS_SIGNER", signer.ref)
	return runInstall(ctx, cluster, "rask from empty")
}

// pushSourceImages builds every image the governed stack's render names (scripts/stack_values.sh) from `src` and pushes
// each to `registry` under library/<image>, where a cluster from emptyCluster pulls it with the render unchanged. `tool`
// is a container that can render the chart (withRenderableChart).
func (m *Rask) pushSourceImages(ctx context.Context, src *dagger.Directory, tool *dagger.Container, registry *dagger.Service) error {
	images, err := tool.WithExec([]string{"bash", "-c", "RELEASE=rask . scripts/stack_values.sh && helm template rask ./chart \"${HELM_SET[@]}\"" +
		" --api-versions external-secrets.io/v1/ExternalSecret --api-versions generators.external-secrets.io/v1alpha1/Password" +
		" --api-versions generators.external-secrets.io/v1alpha1/VaultDynamicSecret" +
		" | uv run python scripts/side_loaded_images.py --tag dev"}).Stdout(ctx)
	if err != nil {
		return fmt.Errorf("listing the images the render names: %w", err)
	}
	var pushed []sessionImage
	for _, line := range strings.Split(strings.TrimSpace(images), "\n") {
		fields := strings.Fields(line)
		if len(fields) != 2 {
			return fmt.Errorf("side_loaded_images.py printed %q, not `<image> <stem>`", line)
		}
		pushed = append(pushed, sessionImage{ref: fields[0], image: m.Image(src, fields[1], "", "", "", nil, "").AsTarball()})
	}
	return pushImages(ctx, registry, pushed)
}

// sessionImage is one image archive and the reference it is pushed under, below library/ in a session registry.
type sessionImage struct {
	ref   string
	image *dagger.File
}

// pushImages pushes each of `images` to `registry` as library/<ref>, where a cluster from emptyCluster pulls the bare
// reference a render names.
func pushImages(ctx context.Context, registry *dagger.Service, images []sessionImage) error {
	// crane's image runs as a non-root user, and a mounted archive is root's.
	pusher := dag.Container().From(craneImage).WithUser("0").WithServiceBinding("rask-registry", registry)
	for i, pushed := range images {
		archive := fmt.Sprintf("/images/%d.tar", i)
		pusher = pusher.
			WithMountedFile(archive, pushed.image).
			WithExec([]string{"push", "--insecure", archive, "rask-registry:5000/library/" + pushed.ref}, dagger.ContainerWithExecOpts{UseEntrypoint: true})
	}
	if _, err := pusher.Sync(ctx); err != nil {
		return fmt.Errorf("pushing the images to the session registry: %w", err)
	}
	return nil
}

// sessionRegistry starts the registry a run's lane pushes to and reads from. Its storage lives only as long as the
// service, which forces two things. It is keyed by `run`, or a later session's push is answered from Dagger's cache and
// the registry stays empty. It is started here, so it runs until the session ends: a service no exec binds is stopped,
// and the next step would find a new, empty one and its pods in ImagePullBackOff.
func sessionRegistry(ctx context.Context, run string) (*dagger.Service, error) {
	registry, err := dag.Container().From(registryImage).WithEnvVariable("RUN", run).WithExposedPort(5000).
		AsService(dagger.ContainerAsServiceOpts{UseEntrypoint: true}).Start(ctx)
	if err != nil {
		return nil, fmt.Errorf("starting the session registry: %w", err)
	}
	return registry, nil
}

// metricsAPI is whether a lane's cluster serves the resource metrics API (metrics.k8s.io). Without it the catalog's
// autoscaler scales nothing, which keeps a lane's pods as they are, but its ScalingActive condition stays False, which
// Argo CD from 3.5 reports as Degraded with "could not find version \"v2\" of autoscaling/HorizontalPodAutoscaler".
type metricsAPI bool

const (
	withoutMetrics metricsAPI = false
	withMetrics    metricsAPI = true
)

// emptyCluster is an empty k3s that pulls through `registry` first (k3sRegistries) and writes its kubeconfig to
// `kubeconfig`. Name that volume by `run` too, or an earlier run's kubeconfig satisfies clusterReady's wait.
func emptyCluster(registry *dagger.Service, kubeconfig *dagger.CacheVolume, run string, metrics metricsAPI) *dagger.Service {
	disabled := "traefik"
	if metrics == withoutMetrics {
		disabled += ",metrics-server"
	}
	return dag.Container().From(k3sImage).
		WithNewFile("/usr/bin/entrypoint.sh", k3sEntrypoint, dagger.ContainerWithNewFileOpts{Permissions: 0o755}).
		WithNewFile("/etc/rancher/k3s/registries.yaml", k3sRegistries).
		WithServiceBinding("rask-registry", registry).
		WithMountedCache("/kc", kubeconfig).
		WithMountedTemp("/var/lib/kubelet").
		WithMountedTemp("/var/lib/rancher").
		WithMountedTemp("/var/lib/cni").
		WithMountedTemp("/var/log").
		WithEnvVariable("RUN", run).
		WithExec([]string{"rm", "-f", "/kc/k3s.yaml"}).
		WithExposedPort(6443).
		AsService(dagger.ContainerAsServiceOpts{
			Args: []string{"entrypoint.sh", "sh", "-c", "exec k3s server --bind-address $(ip route | grep src | awk '{print $NF}')" +
				" --tls-san rask-k3s --disable " + disabled + " --egress-selector-mode=disabled" +
				" --write-kubeconfig /kc/k3s.yaml --write-kubeconfig-mode 644"},
			InsecureRootCapabilities: true,
		})
}

// installer is `tool` with kubectl, bound to `k3s` as rask-k3s; a command it runs starts with clusterReady.
func installer(tool *dagger.Container, k3s *dagger.Service, kubeconfig *dagger.CacheVolume, run string) *dagger.Container {
	return tool.
		WithFile("/usr/local/bin/kubectl", kubectlBinary(), dagger.ContainerWithFileOpts{Permissions: 0o755}).
		WithServiceBinding("rask-k3s", k3s).
		WithMountedCache("/kc", kubeconfig).
		WithEnvVariable("RUN", run).
		WithEnvVariable("KUBECONFIG", "/tmp/kubeconfig")
}

// clusterReady waits for the cluster installer binds, writes its kubeconfig where KUBECONFIG names it, and waits for
// its node to be Ready. A command run in installer's container starts with it.
const clusterReady = "set -euo pipefail\nexec 2>&1\nset -x\n" +
	"until [ -s /kc/k3s.yaml ]; do sleep 2; done\n" +
	"sed -E 's#https://[^:/]+:6443#https://rask-k3s:6443#' /kc/k3s.yaml > /tmp/kubeconfig\n" +
	"until [ -n \"$(kubectl get nodes -o name 2>/dev/null)\" ]; do sleep 2; done\n" +
	"kubectl wait --for=condition=Ready node --all --timeout=180s\nset +x\n"

// runInstall is runScript of scripts/install_from_empty.sh.
func runInstall(ctx context.Context, cluster *dagger.Container, what string) (string, error) {
	return runScript(ctx, cluster, "scripts/install_from_empty.sh", what)
}

// runScript runs the command line `script` in `cluster` (installer's container) once clusterReady holds, returning its
// output; a cluster that never readies or a script that exits non-zero returns that output in the error, naming `what`.
func runScript(ctx context.Context, cluster *dagger.Container, script string, what string) (string, error) {
	_, out, err := ranScript(ctx, cluster, script, what)
	return out, err
}

// ranScript is runScript that also returns the container after the script, so a later script reads what this one
// wrote.
func ranScript(ctx context.Context, cluster *dagger.Container, script string, what string) (*dagger.Container, string, error) {
	run := cluster.WithExec([]string{"bash", "-c", clusterReady + script}, dagger.ContainerWithExecOpts{Expect: dagger.ReturnTypeAny})
	out, err := run.Stdout(ctx)
	if err != nil {
		return nil, "", fmt.Errorf("running %s: %w", what, err)
	}
	code, err := run.ExitCode(ctx)
	if err != nil {
		return nil, "", fmt.Errorf("reading %s's exit code: %w", what, err)
	}
	if code != 0 {
		return nil, "", fmt.Errorf("%s did not complete (exit %d):\n%s", what, code, out)
	}
	return run, out, nil
}

// kubectlBinary is the pinned kubectl for the container's own architecture.
func kubectlBinary() *dagger.File {
	return dag.Container().
		From(chartsBaseImage).
		WithExec([]string{"apt-get", "update"}).
		WithExec([]string{"apt-get", "install", "-y", "--no-install-recommends", "curl", "ca-certificates"}).
		WithExec([]string{"sh", "-c", fetchPinned(kubectlSHA256,
			"https://dl.k8s.io/release/"+kubectlVersion+"/bin/linux/${a}/kubectl", "/usr/local/bin/kubectl") +
			"chmod 0755 /usr/local/bin/kubectl"}).
		File("/usr/local/bin/kubectl")
}
