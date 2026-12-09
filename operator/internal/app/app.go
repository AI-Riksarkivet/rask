// Package app wires the operator's manager: the namespaces it watches, its leader election, its probes, and the
// reconcilers with their catalog client.
package app

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/go-logr/logr"
	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"k8s.io/apimachinery/pkg/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/rest"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog"
	"github.com/AI-Riksarkivet/rask/operator/internal/controller"
	"github.com/AI-Riksarkivet/rask/operator/internal/telemetry"
)

// The leader-election lease in the operator's own namespace, and the events the election records.
// +kubebuilder:rbac:groups=coordination.k8s.io,resources=leases,verbs=get;list;watch;create;update;patch
// +kubebuilder:rbac:groups="",resources=events,verbs=create;patch
// +kubebuilder:rbac:groups=events.k8s.io,resources=events,verbs=create;patch

// leaseName names the leader-election lease, one per release namespace.
const leaseName = "rask-operator.rask.dev"

// defaultRecheck is how often a resource is read against the catalog when nothing changed it.
const defaultRecheck = 2 * time.Minute

// Config is the operator's configuration, read from its environment (ConfigFromEnv).
type Config struct {
	// CatalogURL is the catalog's address; its doors' paths are appended to it.
	CatalogURL string
	// CatalogTokenFile holds the pod's projected token for the catalog's audience.
	CatalogTokenFile string
	// Namespace is the operator's own, which holds its leader-election lease.
	Namespace string
	// WatchNamespaces are the namespaces whose resources the operator reconciles; empty means Namespace alone.
	WatchNamespaces []string
	// Recheck is how long after a reconcile a resource is read against the catalog again.
	Recheck time.Duration
	// LeaderElection makes one replica of several the one that reconciles.
	LeaderElection bool
	// HealthAddr serves the liveness and readiness probes; "0" serves none.
	HealthAddr string
	Telemetry  telemetry.Config
}

// ErrMissingSetting is a setting the operator cannot run without.
var ErrMissingSetting = errors.New("a required setting is unset")

// ConfigFromEnv reads the configuration the chart renders.
func ConfigFromEnv() (Config, error) {
	cfg := Config{
		CatalogURL:       os.Getenv("RASK_CATALOG_URL"),
		CatalogTokenFile: os.Getenv("RASK_CATALOG_TOKEN_FILE"),
		Namespace:        os.Getenv("POD_NAMESPACE"),
		Recheck:          defaultRecheck,
		LeaderElection:   true,
		HealthAddr:       ":8081",
		Telemetry: telemetry.Config{
			Endpoint:  os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT"),
			TokenFile: os.Getenv("RASK_OTLP_TOKEN_FILE"),
		},
	}
	for name := range strings.SplitSeq(os.Getenv("WATCH_NAMESPACES"), ",") {
		if name = strings.TrimSpace(name); name != "" {
			cfg.WatchNamespaces = append(cfg.WatchNamespaces, name)
		}
	}

	if raw := os.Getenv("RASK_RECHECK_SECONDS"); raw != "" {
		seconds, err := strconv.Atoi(raw)
		if err != nil || seconds <= 0 {
			return Config{}, fmt.Errorf("RASK_RECHECK_SECONDS must be a positive number of seconds, not %q", raw)
		}

		cfg.Recheck = time.Duration(seconds) * time.Second
	}

	missing := []string{}

	for name, value := range map[string]string{
		"RASK_CATALOG_URL":        cfg.CatalogURL,
		"RASK_CATALOG_TOKEN_FILE": cfg.CatalogTokenFile,
		"POD_NAMESPACE":           cfg.Namespace,
	} {
		if value == "" {
			missing = append(missing, name)
		}
	}

	if len(missing) > 0 {
		return Config{}, fmt.Errorf("%w: %s", ErrMissingSetting, strings.Join(missing, ", "))
	}

	return cfg, nil
}

// Run reconciles until ctx is cancelled, as the identity restConfig authenticates.
func Run(ctx context.Context, restConfig *rest.Config, cfg Config, log *slog.Logger) error {
	ctrl.SetLogger(logr.FromSlogHandler(log.Handler()))

	scheme := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(scheme); err != nil {
		return fmt.Errorf("registering the core kinds: %w", err)
	}

	if err := raskv1alpha1.AddToScheme(scheme); err != nil {
		return fmt.Errorf("registering the lakehouse kinds: %w", err)
	}

	watched := cfg.WatchNamespaces
	if len(watched) == 0 {
		watched = []string{cfg.Namespace}
	}

	namespaces := make(map[string]cache.Config, len(watched))
	for _, name := range watched {
		namespaces[name] = cache.Config{}
	}

	mgr, err := ctrl.NewManager(restConfig, ctrl.Options{
		Scheme: scheme,
		// Only the configured namespaces: a team declares tenants where the platform chose to let it.
		Cache: cache.Options{DefaultNamespaces: namespaces},
		// The controller's metrics are pushed with the rest of its telemetry; no scrape port is opened.
		Metrics:                       metricsserver.Options{BindAddress: "0"},
		HealthProbeBindAddress:        cfg.HealthAddr,
		LeaderElection:                cfg.LeaderElection,
		LeaderElectionID:              leaseName,
		LeaderElectionNamespace:       cfg.Namespace,
		LeaderElectionReleaseOnCancel: true,
	})
	if err != nil {
		return fmt.Errorf("building the manager: %w", err)
	}

	doors, err := catalog.New(cfg.CatalogURL, cfg.CatalogTokenFile, otelhttp.NewTransport(nil))
	if err != nil {
		return fmt.Errorf("building the catalog client: %w", err)
	}

	if err := controller.IndexFields(ctx, mgr); err != nil {
		return err
	}

	if err := register(mgr, doors, cfg.Recheck); err != nil {
		return err
	}

	if err := mgr.AddHealthzCheck("ping", healthz.Ping); err != nil {
		return fmt.Errorf("adding the liveness check: %w", err)
	}

	if err := mgr.AddReadyzCheck("ping", healthz.Ping); err != nil {
		return fmt.Errorf("adding the readiness check: %w", err)
	}

	log.InfoContext(ctx, "operator starting", "namespace", cfg.Namespace, "watching", watched)

	if err := mgr.Start(ctx); err != nil {
		return fmt.Errorf("running the manager: %w", err)
	}

	return nil
}

// register adds a reconciler of each kind the operator declares to the manager, every one calling doors and reading
// what it declares again after recheck.
func register(mgr ctrl.Manager, doors *catalog.Client, recheck time.Duration) error {
	events := mgr.GetEventRecorder("rask-operator")
	reconcilers := []interface{ SetupWithManager(ctrl.Manager) error }{
		&controller.LakehouseProjectReconciler{Client: mgr.GetClient(), Catalog: doors, Events: events, Recheck: recheck},
		&controller.LakehouseWarehouseReconciler{Client: mgr.GetClient(), Catalog: doors, Events: events, Recheck: recheck},
		&controller.LakehouseRoleReconciler{Client: mgr.GetClient(), Catalog: doors, Events: events, Recheck: recheck},
		&controller.LakehouseGrantReconciler{Client: mgr.GetClient(), Catalog: doors, Events: events, Recheck: recheck},
	}

	for _, r := range reconcilers {
		if err := r.SetupWithManager(mgr); err != nil {
			return err
		}
	}

	return nil
}
