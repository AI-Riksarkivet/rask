package main

import (
	"context"
	"fmt"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

// The empty cluster and its image source, pinned. k3s v1.31 matches the kind node the e2e lanes ran on.
const (
	k3sImage       = "rancher/k3s:v1.31.2-k3s1"
	registryImage  = "registry:2.8.3"
	craneImage     = "gcr.io/go-containerregistry/crane:v0.20.3@sha256:fc86bcad43a000c2a1ca926a1e167db26c053cebc3fa5d14285c72773fb8c11d"
	kubectlVersion = "v1.31.2"
)

// k3sEntrypoint moves the container's processes out of the root cgroup before k3s starts, so the kubelet can enable
// the controllers it needs under cgroup v2; k3s inside a container cannot start its pods without it. Taken from moby's
// hack/dind (Apache 2.0), as k3d and the daggerverse k3s module do.
const k3sEntrypoint = `#!/bin/sh
set -eu
if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
  mkdir -p /sys/fs/cgroup/init
  xargs -rn1 < /sys/fs/cgroup/cgroup.procs > /sys/fs/cgroup/init/cgroup.procs || :
  sed -e 's/ / +/g' -e 's/^/+/' < /sys/fs/cgroup/cgroup.controllers > /sys/fs/cgroup/cgroup.subtree_control
fi
exec "$@"
`

// k3sRegistries sends every Docker Hub pull, and every pull from ECR Public, through the session's registry first. rask's
// images render as a bare `<component>:<tag>` (image.localImages), which containerd reads as
// docker.io/library/<component>, so pushing them under library/ makes them pullable with the render unchanged; the
// GitOps lane copies the images Argo CD names from ECR Public under docker/library/ (mirrorArgoCDImages). Anything the
// registry lacks falls through to its own registry.
const k3sRegistries = `mirrors:
  docker.io:
    endpoint:
      - "http://rask-registry:5000"
  public.ecr.aws:
    endpoint:
      - "http://rask-registry:5000"
`

// InstallFromEmpty installs rask onto an empty cluster the way a platform team does ([[XC-133]], ADR 0153): an empty
// k3s, the development prerequisites and stand-ins from deploy/fixtures, then the product chart, until every workload
// is Ready (scripts/install_from_empty.sh). The images the render names are built from this source and served to the
// cluster by a registry inside the session, so the same call runs on a laptop and in CI with nothing but Dagger.
//
// Returns the install's output; a failed install returns its diagnostics in the error.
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

	kubeconfig := dag.CacheVolume("rask-install-from-empty-kubeconfig-" + run)
	return runInstall(ctx, installer(tool, emptyCluster(registry, kubeconfig, run, withoutMetrics), kubeconfig, run), "rask from empty")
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

// sessionRegistry starts the registry a run's lane pushes to and reads from, keyed by `run`, and returns it running. Its
// storage lives only as long as the service, so whatever fills it must run against this run's instance: keyed by the
// run, every exec that binds it is a new cache key, where an unkeyed registry let a later session reuse an earlier
// one's cached push and pull from an empty registry (measured 2026-11-03: the second `Lakehouse` of rc.2 ran its
// `crane copy` CACHED and every catalog pod went ImagePullBackOff). It is started here, so it runs until the session
// ends: a service no exec binds is stopped, and its storage with it, so a registry left to start on demand is a new,
// empty one for the step after a pause (measured 2026-11-07: every rask image fell through to Docker Hub and sat in
// ImagePullBackOff; 2026-11-29, CI run 46265041806: the registry logged a second start between the push and cosign's
// read, which answered "entity not found in registry").
func sessionRegistry(ctx context.Context, run string) (*dagger.Service, error) {
	registry, err := dag.Container().From(registryImage).WithEnvVariable("RUN", run).WithExposedPort(5000).
		AsService(dagger.ContainerAsServiceOpts{UseEntrypoint: true}).Start(ctx)
	if err != nil {
		return nil, fmt.Errorf("starting the session registry: %w", err)
	}
	return registry, nil
}

// metricsAPI is whether a lane's cluster serves the resource metrics API (metrics.k8s.io). A lane that judges the
// release's health needs it, as every platform running the chart's catalog autoscaler does: without it the autoscaler's
// ScalingActive condition stays False, which Argo CD from 3.5 reads as Degraded on every sync (measured 2026-12-20 on
// the GitOps lane: its sync result read "could not find version \"v2\" of autoscaling/HorizontalPodAutoscaler", Argo
// CD's rewording of the metrics API's 404). A lane whose catalog pods must stay as they are omits it, so the autoscaler
// holds `minReplicas` and scales nothing.
type metricsAPI bool

const (
	withoutMetrics metricsAPI = false
	withMetrics    metricsAPI = true
)

// emptyCluster is an empty k3s whose Docker Hub pulls go through `registry` first (k3sRegistries), writing its
// kubeconfig to `kubeconfig`. `run` keys the service, so each call starts a cluster of its own; the kubeconfig volume is
// named by the same run, so no earlier run's kubeconfig satisfies clusterReady's wait. `metrics` says whether the
// cluster serves the resource metrics API through k3s's own metrics-server.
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

// runInstall runs scripts/install_from_empty.sh in `cluster` (installer's container), returning its output; a cluster
// that never readies or an install that fails returns that output in the error, naming `what`.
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

// kubectlBinary is the pinned kubectl for the client side of InstallFromEmpty, read off the release archive for the
// container's own architecture, as helmBinary does.
func kubectlBinary() *dagger.File {
	return dag.Container().
		From(chartsBaseImage).
		WithExec([]string{"apt-get", "update"}).
		WithExec([]string{"apt-get", "install", "-y", "--no-install-recommends", "curl", "ca-certificates"}).
		WithExec([]string{"sh", "-c", "set -eu; a=\"$(dpkg --print-architecture)\"; " +
			"curl -fsSLo /usr/local/bin/kubectl https://dl.k8s.io/release/" + kubectlVersion + "/bin/linux/${a}/kubectl && chmod 0755 /usr/local/bin/kubectl"}).
		File("/usr/local/bin/kubectl")
}
