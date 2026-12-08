// Package telemetry exports the operator's traces, metrics and logs as the lakehouse's services export theirs (ADR
// 0215): plain OTLP/HTTP to the platform's gateway, each export presenting the pod's projected token for the gateway's
// audience, so no telemetry credential exists. The controller's own Prometheus metrics ride the same push, and nothing
// serves a scrape port.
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

	"github.com/AI-Riksarkivet/rask/operator/internal/identity"
)

// scope names the operator's own logs and spans.
const scope = "rask.operator"

// Config is where telemetry goes. The exporters read the standard OTEL_* variables themselves.
type Config struct {
	// Endpoint is OTEL_EXPORTER_OTLP_ENDPOINT; empty, nothing is exported and logs go to stdout only.
	Endpoint string
	// TokenFile holds the pod's projected token for the gateway's audience, presented on every export.
	TokenFile string
}

// Shutdown flushes and stops the exporters.
type Shutdown func(context.Context) error

// Start installs the global tracer and meter providers and returns the operator's logger. Logs always reach stdout,
// which the platform's log shipper reads, and reach the gateway too when an endpoint is configured.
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

	spans, err := otlptracehttp.New(ctx, otlptracehttp.WithHTTPClient(httpClient))
	if err != nil {
		return nil, nil, fmt.Errorf("starting the span exporter: %w", err)
	}

	tracer := sdktrace.NewTracerProvider(sdktrace.WithBatcher(spans), sdktrace.WithResource(res))

	points, err := otlpmetrichttp.New(ctx, otlpmetrichttp.WithHTTPClient(httpClient))
	if err != nil {
		return nil, nil, errors.Join(fmt.Errorf("starting the metric exporter: %w", err), tracer.Shutdown(ctx))
	}

	meter := sdkmetric.NewMeterProvider(
		sdkmetric.WithReader(sdkmetric.NewPeriodicReader(points,
			sdkmetric.WithProducer(prometheus.NewMetricProducer(prometheus.WithGatherer(ctrlmetrics.Registry))))),
		sdkmetric.WithResource(res),
	)

	records, err := otlploghttp.New(ctx, otlploghttp.WithHTTPClient(httpClient))
	if err != nil {
		return nil, nil, errors.Join(fmt.Errorf("starting the log exporter: %w", err), tracer.Shutdown(ctx),
			meter.Shutdown(ctx))
	}

	logs := sdklog.NewLoggerProvider(sdklog.WithProcessor(sdklog.NewBatchProcessor(records)), sdklog.WithResource(res))

	otel.SetTracerProvider(tracer)
	otel.SetMeterProvider(meter)
	otel.SetTextMapPropagator(propagation.NewCompositeTextMapPropagator(propagation.TraceContext{}, propagation.Baggage{}))

	logger := slog.New(slog.NewMultiHandler(stdout, otelslog.NewHandler(scope, otelslog.WithLoggerProvider(logs))))
	shutdown := func(ctx context.Context) error {
		return errors.Join(tracer.Shutdown(ctx), meter.Shutdown(ctx), logs.Shutdown(ctx))
	}

	return logger, shutdown, nil
}
