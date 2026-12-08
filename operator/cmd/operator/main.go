// Command operator reconciles the lakehouse resources a cluster holds from git with the catalog (ADR 0235).
package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"time"

	ctrl "sigs.k8s.io/controller-runtime"

	"github.com/AI-Riksarkivet/rask/operator/internal/app"
	"github.com/AI-Riksarkivet/rask/operator/internal/telemetry"
)

// flushTimeout bounds the last telemetry export at shutdown.
const flushTimeout = 10 * time.Second

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, "operator:", err)
		os.Exit(1)
	}
}

func run() error {
	cfg, err := app.ConfigFromEnv()
	if err != nil {
		return err
	}

	ctx := ctrl.SetupSignalHandler()

	log, shutdown, err := telemetry.Start(ctx, cfg.Telemetry)
	if err != nil {
		return err
	}

	restConfig, err := ctrl.GetConfig()
	if err != nil {
		return errors.Join(fmt.Errorf("reading the cluster's address: %w", err), flush(shutdown))
	}

	return errors.Join(app.Run(ctx, restConfig, cfg, log), flush(shutdown))
}

func flush(shutdown telemetry.Shutdown) error {
	ctx, cancel := context.WithTimeout(context.Background(), flushTimeout)
	defer cancel()

	return shutdown(ctx)
}
