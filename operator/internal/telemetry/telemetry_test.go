package telemetry_test

import (
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"

	"go.opentelemetry.io/otel"
	collogspb "go.opentelemetry.io/proto/otlp/collector/logs/v1"
	colmetricspb "go.opentelemetry.io/proto/otlp/collector/metrics/v1"
	metricspb "go.opentelemetry.io/proto/otlp/metrics/v1"
	"google.golang.org/protobuf/proto"

	"rask.dev/operator/internal/telemetry"
)

// gateway stands in for the platform's: it takes only what bears the pod's token, and keeps the text of each log record
// and the exporters that say it refused them.
type gateway struct {
	// refused is the paths it answers 400.
	refused []string

	mu    sync.Mutex
	texts []string
	lost  []string
}

func (g *gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Header.Get("Authorization") != "Bearer the-pods-token" {
		http.Error(w, "not the pod's token", http.StatusUnauthorized)

		return
	}

	if slices.Contains(g.refused, r.URL.Path) {
		http.Error(w, "refused", http.StatusBadRequest)

		return
	}

	body, err := io.ReadAll(r.Body)
	if err != nil {
		http.Error(w, "no body", http.StatusBadRequest)

		return
	}

	g.mu.Lock()
	defer g.mu.Unlock()

	switch r.URL.Path {
	case "/v1/logs":
		err = g.keepTexts(body)
	case "/v1/metrics":
		err = g.keepLost(body)
	}

	if err != nil {
		http.Error(w, "not an export of this signal", http.StatusBadRequest)
	}
}

func (g *gateway) keepTexts(body []byte) error {
	var sent collogspb.ExportLogsServiceRequest
	if err := proto.Unmarshal(body, &sent); err != nil {
		return err
	}

	for _, resource := range sent.GetResourceLogs() {
		for _, scope := range resource.GetScopeLogs() {
			for _, record := range scope.GetLogRecords() {
				g.texts = append(g.texts, record.GetBody().GetStringValue())
			}
		}
	}

	return nil
}

func (g *gateway) keepLost(body []byte) error {
	var sent colmetricspb.ExportMetricsServiceRequest
	if err := proto.Unmarshal(body, &sent); err != nil {
		return err
	}

	for _, resource := range sent.GetResourceMetrics() {
		for _, scope := range resource.GetScopeMetrics() {
			for _, metric := range scope.GetMetrics() {
				if metric.GetName() == "otel.sdk.exporter.operation.duration" {
					g.lost = append(g.lost, refusedExporters(metric.GetHistogram().GetDataPoints())...)
				}
			}
		}
	}

	return nil
}

func refusedExporters(points []*metricspb.HistogramDataPoint) []string {
	exporters := []string{}

	for _, point := range points {
		exporter, status := "", int64(0)

		for _, attribute := range point.GetAttributes() {
			switch attribute.GetKey() {
			case "otel.component.type":
				exporter = attribute.GetValue().GetStringValue()
			case "http.response.status_code":
				status = attribute.GetValue().GetIntValue()
			}
		}

		if status == http.StatusBadRequest {
			exporters = append(exporters, exporter)
		}
	}

	return exporters
}

// serve runs the gateway, clears the telemetry settings of the environment, and answers the gateway's address.
func serve(t *testing.T, platform *gateway) string {
	t.Helper()

	server := httptest.NewServer(platform)
	t.Cleanup(server.Close)

	// Dagger sets a variable for each single signal, and those win over the shared one.
	for _, entry := range os.Environ() {
		if name, _, _ := strings.Cut(entry, "="); strings.HasPrefix(name, "OTEL_") {
			t.Setenv(name, "")
		}
	}

	return server.URL
}

// start starts the operator's telemetry with the pod's token.
func start(t *testing.T, endpoint string) (*slog.Logger, telemetry.Shutdown) {
	t.Helper()

	token := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(token, []byte("the-pods-token"), 0o600); err != nil {
		t.Fatal(err)
	}

	log, shutdown, err := telemetry.Start(t.Context(), telemetry.Config{Endpoint: endpoint, TokenFile: token})
	if err != nil {
		t.Fatal(err)
	}

	return log, shutdown
}

// Where the debug level is on, client-go logs the body of each request it makes to the Kubernetes API.
func TestTheGatewayGetsNoDebugRecord(t *testing.T) {
	platform := &gateway{}
	endpoint := serve(t, platform)
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)

	log, shutdown := start(t, endpoint)

	log.DebugContext(t.Context(), "Request Body")
	log.InfoContext(t.Context(), "operator starting")

	if err := shutdown(t.Context()); err != nil {
		t.Fatal(err)
	}

	if got, want := platform.texts, []string{"operator starting"}; !slices.Equal(got, want) {
		t.Errorf("the gateway got %q, want %q", got, want)
	}
}

// The gateway refuses a stopping operator's last spans and records here, so only its last export of metrics can say so.
func TestWhatTheGatewayRefusesIsCounted(t *testing.T) {
	platform := &gateway{refused: []string{"/v1/traces", "/v1/logs"}}
	endpoint := serve(t, platform)
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
	t.Setenv("OTEL_GO_X_OBSERVABILITY", "true")

	log, shutdown := start(t, endpoint)

	_, span := otel.Tracer("test").Start(t.Context(), "a reconcile")
	span.End()
	log.InfoContext(t.Context(), "operator starting")

	if err := shutdown(t.Context()); err == nil {
		t.Error("the shutdown did not say that its last exports were refused")
	}

	slices.Sort(platform.lost)

	if want := []string{"otlp_http_log_exporter", "otlp_http_span_exporter"}; !slices.Equal(platform.lost, want) {
		t.Errorf("the metrics say %q was refused, want %q", platform.lost, want)
	}
}
