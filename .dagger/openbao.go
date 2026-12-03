package main

import (
	"context"
	"fmt"
	"regexp"

	"dagger/rask/internal/dagger"
)

// openbaoValues is where the development secret store fixture pins its image, the one pin the chart suite's store is
// read from too, so the converge a test runs and the store the estate runs cannot drift apart.
const openbaoValues = "deploy/fixtures/openbao/chart/values.yaml"

// openbaoPin reads the fixture's `image:` line.
var openbaoPin = regexp.MustCompile(`(?m)^image:[ \t]*(openbao/openbao:[^ \t\n]+)[ \t]*$`)

// openbaoBinary is the static `bao` of the fixture's pinned image, which `make openbao` exports to `.localbin/bao`.
func openbaoBinary(ctx context.Context, values *dagger.File) (*dagger.File, error) {
	contents, err := values.Contents(ctx)
	if err != nil {
		return nil, err
	}
	pin := openbaoPin.FindStringSubmatch(contents)
	if pin == nil {
		return nil, fmt.Errorf("no `image: openbao/openbao:<tag>` line in %s", openbaoValues)
	}
	return dag.Container().From(pin[1]).File("/bin/bao"), nil
}
