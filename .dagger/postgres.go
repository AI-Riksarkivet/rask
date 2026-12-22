package main

import (
	"context"
	"fmt"
	"regexp"
	"strings"

	"dagger/rask/internal/dagger"
)

// postgresValues is where the Postgres fixture pins its image, which the suite's server is read from too.
const postgresValues = "deploy/fixtures/postgres/chart/values.yaml"

// postgresPin reads the fixture's `image:` line: `postgres:<major>.<minor>@sha256:<digest>`.
var postgresPin = regexp.MustCompile(`(?m)^image:[ \t]*(postgres:([0-9]+)\.[0-9]+@sha256:[0-9a-f]{64})[ \t]*$`)

// postgresAssembly lays the image's server out as one directory that runs from wherever it is copied, as an ordinary
// user, on a host with glibc 2.39 or newer (Ubuntu 22.04 has 2.35).
//
//   - The bin and share directories keep their relative layout, by which the server finds the second from the first.
//   - The share directory's symlinks are resolved: `postgresql.conf.sample` links one level up, and initdb needs it.
//   - `libs/` holds every shared library the server loads that glibc does not provide, since the host may lack it or
//     have another version.
//   - The JIT provider is left out: it pulls in LLVM, and the suite's server runs with `jit=off`.
const postgresAssembly = `set -eu
major="$1"
mkdir -p /out/lib/postgresql /out/share/postgresql /out/libs
cp -a "/usr/lib/postgresql/$major" /out/lib/postgresql/
rm -rf "/out/lib/postgresql/$major/lib/llvmjit.so" "/out/lib/postgresql/$major/lib/llvmjit_types.bc" "/out/lib/postgresql/$major/lib/bitcode"
cp -RL "/usr/share/postgresql/$major" /out/share/postgresql/
for object in "/out/lib/postgresql/$major/bin/"* "/out/lib/postgresql/$major/lib/"*.so; do ldd "$object" || true; done \
  | awk '$2 == "=>" && $3 ~ /^\// {print $3}' | sort -u | while read -r library; do
    case "$(dpkg -S "$(readlink -f "$library")" 2>/dev/null || echo unowned)" in
      libc6:*) ;;
      *) cp -L "$library" /out/libs/ ;;
    esac
  done
`

// postgresImage is the fixture's pinned Postgres image and its major version, read from its values file.
func postgresImage(ctx context.Context, values *dagger.File) (image string, major string, err error) {
	contents, err := values.Contents(ctx)
	if err != nil {
		return "", "", err
	}
	pin := postgresPin.FindStringSubmatch(contents)
	if pin == nil {
		return "", "", fmt.Errorf("no `image: postgres:<major>.<minor>@sha256:<digest>` line in %s", postgresValues)
	}
	return pin[1], pin[2], nil
}

// postgresInstall is the fixture's pinned Postgres server as one relocatable directory. Root conftest.py looks for it at
// `.localbin/postgres`.
func postgresInstall(ctx context.Context, values *dagger.File) (*dagger.Directory, error) {
	image, major, err := postgresImage(ctx, values)
	if err != nil {
		return nil, err
	}
	return dag.Container().
		From(image).
		WithExec([]string{"sh", "-c", strings.TrimSpace(postgresAssembly), "assemble", major}).
		Directory("/out"), nil
}

// PostgresInstall exports the development fixture's pinned Postgres server as one relocatable directory, the server
// the offline suite's Postgres fixture runs (`make postgres` writes it to `.localbin/postgres`).
func (m *Rask) PostgresInstall(
	ctx context.Context,
	// +defaultPath="/deploy/fixtures/postgres/chart/values.yaml"
	// +optional
	values *dagger.File,
) (*dagger.Directory, error) {
	return postgresInstall(ctx, values)
}
