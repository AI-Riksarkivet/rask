package main

import (
	"context"
	"fmt"
	"regexp"

	"dagger/rask/internal/dagger"
)

// openbaoValues is where the secret store fixture pins its image, which the chart suite's `bao` is read from too.
const openbaoValues = "deploy/fixtures/openbao/chart/values.yaml"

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
