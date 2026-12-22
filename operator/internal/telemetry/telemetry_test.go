package telemetry_test

import (
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"

	collogspb "go.opentelemetry.io/proto/otlp/collector/logs/v1"
	"google.golang.org/protobuf/proto"

	"rask.dev/operator/internal/telemetry"
)

// gateway stands in for the platform's: it takes only what bears the pod's token, and keeps the text of each log record.
type gateway struct {
	mu    sync.Mutex
	texts []string
}

func (g *gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Header.Get("Authorization") != "Bearer the-pods-token" {
		http.Error(w, "not the pod's token", http.StatusUnauthorized)

		return
	}

	if r.URL.Path != "/v1/logs" {
		return
	}

	var sent collogspb.ExportLogsServiceRequest

	body, err := io.ReadAll(r.Body)
	if err != nil || proto.Unmarshal(body, &sent) != nil {
		http.Error(w, "not an export of logs", http.StatusBadRequest)

		return
	}

	g.mu.Lock()
	defer g.mu.Unlock()

	for _, resource := range sent.GetResourceLogs() {
		for _, scope := range resource.GetScopeLogs() {
			for _, record := range scope.GetLogRecords() {
				g.texts = append(g.texts, record.GetBody().GetStringValue())
			}
		}
	}
}

func (g *gateway) got() []string {
	g.mu.Lock()
	defer g.mu.Unlock()

	return slices.Clone(g.texts)
}

// Where the debug level is on, client-go logs the body of each request it makes to the Kubernetes API.
func TestTheGatewayGetsNoDebugRecord(t *testing.T) {
	platform := &gateway{}
	server := httptest.NewServer(platform)
	t.Cleanup(server.Close)

	// Dagger sets a variable for each single signal, and those win over the shared one.
	for _, entry := range os.Environ() {
		if name, _, _ := strings.Cut(entry, "="); strings.HasPrefix(name, "OTEL_") {
			t.Setenv(name, "")
		}
	}

	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", server.URL)

	token := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(token, []byte("the-pods-token"), 0o600); err != nil {
		t.Fatal(err)
	}

	log, shutdown, err := telemetry.Start(t.Context(), telemetry.Config{Endpoint: server.URL, TokenFile: token})
	if err != nil {
		t.Fatal(err)
	}

	log.DebugContext(t.Context(), "Request Body")
	log.InfoContext(t.Context(), "operator starting")

	if err := shutdown(t.Context()); err != nil {
		t.Fatal(err)
	}

	if got, want := platform.got(), []string{"operator starting"}; !slices.Equal(got, want) {
		t.Errorf("the gateway got %q, want %q", got, want)
	}
}
