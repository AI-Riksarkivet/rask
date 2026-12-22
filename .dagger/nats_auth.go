package main

import (
	"context"
	"encoding/json"

	"dagger/rask/internal/dagger"
)

// natsBoxImage is the nats-box of the NATS fixture and the openbao fixture's `mintImage`; the lane mints keys with its nsc.
const natsBoxImage = "natsio/nats-box:0.20.2"

// natsStreamJobImage is the chart's `nats.streamJobImage`, whose nats CLI runs the stream Job's rendered scripts.
const natsStreamJobImage = "natsio/nats-box:0.20.2"

// busSignerDockerfile builds the NATS fixture's stand-in signer image; its `build` stage is the binary the lane runs.
const busSignerDockerfile = ".docker/bus-signer.dockerfile"

// NatsAuth checks the chart's NATS permission table (`nats.auth.users`), the services' own bus connections and the
// maintenance worker's queue against a clustered NATS configured as the fixture configures it.
//
//	dagger call nats-auth
//	dagger call nats-auth --values=<a values file carrying nats.auth.users>
//
// The binaries run as processes beside pytest, because the test writes the broker's config, reads its log, and stops and
// starts the signers, which a Dagger service binding does not allow. They are static builds, so they run in the uv image.
// `images.json` names where each came from, and the test refuses an image the chart and the fixture do not deploy.
func (m *Rask) NatsAuth(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// The values file the permission table is read from, under `nats.auth.users`.
	// +defaultPath="/chart/values.yaml"
	// +optional
	values *dagger.File,
) (string, error) {
	manifest, err := json.Marshal(map[string]string{
		"nats-server": natsImage,
		"nsc":         natsBoxImage,
		"box/nats":    natsBoxImage,
		"job/nats":    natsStreamJobImage,
		"bus-signer":  busSignerDockerfile,
	})
	if err != nil {
		return "", err
	}
	executable := dagger.DirectoryWithFileOpts{Permissions: 0o755}
	tools := dag.Directory().
		WithFile("nats-server", dag.Container().From(natsImage).File("/usr/local/bin/nats-server"), executable).
		WithFile("nsc", dag.Container().From(natsBoxImage).File("/usr/local/bin/nsc"), executable).
		WithFile("box/nats", dag.Container().From(natsBoxImage).File("/usr/local/bin/nats"), executable).
		WithFile("job/nats", dag.Container().From(natsStreamJobImage).File("/usr/local/bin/nats"), executable).
		WithFile("bus-signer", src.DockerBuild(dagger.DirectoryDockerBuildOpts{Dockerfile: busSignerDockerfile, Target: "build"}).File("/out/bus-signer"), executable).
		WithNewFile("images.json", string(manifest))
	// The worker reads which table holds a key from the catalog's database.
	postgres, err := postgresInstall(ctx, src.File(postgresValues))
	if err != nil {
		return "", err
	}

	return m.base(src).
		With(withRenderableChart).
		WithDirectory("/src/.localbin/postgres", postgres).
		WithDirectory("/opt/nats-auth", tools).
		WithFile("/opt/nats-auth/values.yaml", values).
		WithEnvVariable("RASK_NATS_AUTH_TOOLS", "/opt/nats-auth").
		WithEnvVariable("RASK_NATS_AUTH_VALUES", "/opt/nats-auth/values.yaml").
		// `--timeout` finds a hang, as in pytestArgv. `--require-live` fails the lane on a skipped test.
		WithExec([]string{
			"uv", "run", "--no-sync", "pytest", "tests/e2e-py/test_nats_admits_each_client_only_to_its_own_subjects.py",
			"tests/e2e-py/test_two_workers_share_the_queue_and_a_dead_ones_task_goes_to_the_other.py",
			"-m", "nats_auth", "-v", "-rs", "-p", "no:cacheprovider", "--timeout=600", "--timeout-method=thread", "--require-live",
		}).
		Stdout(ctx)
}
