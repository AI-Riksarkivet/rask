// Package telemetry pushes the operator's traces, metrics (the controller's Prometheus ones included) and logs over
// OTLP/HTTP to the platform's gateway, presenting the pod's projected token.
package telemetry

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"

	"go.opentelemetry.io/contrib/bridges/otelslog"
	"go.opentelemetry.io/contrib/bridges/prometheus"
	"go.opentelemetry.io/contrib/processors/minsev"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploghttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetrichttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	sdklog "go.opentelemetry.io/otel/sdk/log"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	ctrlmetrics "sigs.k8s.io/controller-runtime/pkg/metrics"

	"rask.dev/operator/internal/identity"
)

// scope names the operator's own logs and spans.
const scope = "rask.operator"

// Config is where telemetry goes. The exporters read the standard OTEL_* variables themselves.
type Config struct {
	// Endpoint is OTEL_EXPORTER_OTLP_ENDPOINT; empty, nothing is exported and logs go to stdout only.
	Endpoint string
	// TokenFile holds the pod's projected token for the gateway's audience.
	TokenFile string
}

// Shutdown flushes and stops the exporters.
type Shutdown func(context.Context) error

// Start installs the global tracer and meter providers and returns the operator's logger, which writes to stdout and,
// where an endpoint is configured, to the gateway.
func Start(ctx context.Context, cfg Config) (*slog.Logger, Shutdown, error) {
	stdout := slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo})
	if cfg.Endpoint == "" {
		return slog.New(stdout), func(context.Context) error { return nil }, nil
	}

	signed, err := identity.Transport(cfg.TokenFile, nil)
	if err != nil {
		return nil, nil, fmt.Errorf("presenting the telemetry token: %w", err)
	}

	httpClient := &http.Client{Transport: signed}

	res, err := resource.Merge(resource.Default(), resource.Environment())
	if err != nil {
		return nil, nil, fmt.Errorf("describing the operator's resource: %w", err)
	}

	points, err := otlpmetrichttp.New(ctx, otlpmetrichttp.WithHTTPClient(httpClient))
	if err != nil {
		return nil, nil, fmt.Errorf("starting the metric exporter: %w", err)
	}

	meter := sdkmetric.NewMeterProvider(
		sdkmetric.WithReader(sdkmetric.NewPeriodicReader(points,
			sdkmetric.WithProducer(prometheus.NewMetricProducer(prometheus.WithGatherer(ctrlmetrics.Registry))))),
		sdkmetric.WithResource(res),
	)
	// The exporters below count what they lose on the meter provider that is global when they are built.
	otel.SetMeterProvider(meter)

	spans, err := otlptracehttp.New(ctx, otlptracehttp.WithHTTPClient(httpClient))
	if err != nil {
		return nil, nil, errors.Join(fmt.Errorf("starting the span exporter: %w", err), meter.Shutdown(ctx))
	}

	tracer := sdktrace.NewTracerProvider(sdktrace.WithBatcher(spans), sdktrace.WithResource(res))

	records, err := otlploghttp.New(ctx, otlploghttp.WithHTTPClient(httpClient))
	if err != nil {
		return nil, nil, errors.Join(fmt.Errorf("starting the log exporter: %w", err), tracer.Shutdown(ctx),
			meter.Shutdown(ctx))
	}

	// Without a lowest level the gateway also gets the debug records of client-go, which hold the body of each request to
	// the Kubernetes API.
	logs := sdklog.NewLoggerProvider(
		sdklog.WithProcessor(minsev.NewLogProcessor(sdklog.NewBatchProcessor(records), minsev.SeverityInfo)),
		sdklog.WithResource(res),
	)

	otel.SetTracerProvider(tracer)
	otel.SetTextMapPropagator(propagation.NewCompositeTextMapPropagator(propagation.TraceContext{}, propagation.Baggage{}))

	logger := slog.New(slog.NewMultiHandler(stdout, otelslog.NewHandler(scope, otelslog.WithLoggerProvider(logs))))
	shutdown := func(ctx context.Context) error {
		// The meter last, so what the other two lose now is still counted.
		return errors.Join(tracer.Shutdown(ctx), logs.Shutdown(ctx), meter.Shutdown(ctx))
	}

	return logger, shutdown, nil
}
