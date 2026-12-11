// Package app wires the operator's manager: the namespaces it watches, its leader election, its probes, and the
// reconcilers with their catalog client.
package app

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"os"
	"slices"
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
	"sigs.k8s.io/controller-runtime/pkg/config"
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

// defaultRecheck is how often a resource is read against the catalog when nothing changed it: often enough that a
// change made behind the declaration is corrected within minutes, and seldom enough that an estate of a few hundred
// resources asks the catalog a few times a second at most.
const defaultRecheck = 5 * time.Minute

// reconcileTimeout bounds one reconcile, which makes a handful of catalog calls each bounded on its own, so a reconcile
// that cannot finish gives its worker back to the other resources of its kind.
const reconcileTimeout = 2 * time.Minute

// Config is the operator's configuration, read from its environment (ConfigFromEnv).
type Config struct {
	// CatalogURL is the catalog's address; its doors' paths are appended to it.
	CatalogURL string
	// CatalogTokenFile holds the pod's projected token for the catalog's audience.
	CatalogTokenFile string
	// Namespace is the operator's own, which holds its leader-election lease.
	Namespace string
	// Watch maps each namespace whose resources the operator reconciles to what they may declare. Namespace is always
	// watched, and may declare any id unless Watch names it with lists of its own.
	Watch controller.Scope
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
	if raw := os.Getenv("RASK_WATCH"); raw != "" {
		if err := json.Unmarshal([]byte(raw), &cfg.Watch); err != nil {
			return Config{}, fmt.Errorf("RASK_WATCH must map each watched namespace to its projects and warehouses: %w", err)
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

	scope := scopeOf(cfg)
	if err := scope.Validate(); err != nil {
		return err
	}

	namespaces := make(map[string]cache.Config, len(scope))
	watched := make([]string, 0, len(scope))

	for name := range scope {
		namespaces[name] = cache.Config{}
		watched = append(watched, name)
	}

	slices.Sort(watched)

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
		Controller:                    config.Controller{ReconciliationTimeout: reconcileTimeout},
	})
	if err != nil {
		return fmt.Errorf("building the manager: %w", err)
	}

	doors, err := catalog.New(cfg.CatalogURL, cfg.CatalogTokenFile, func(next http.RoundTripper) http.RoundTripper {
		return otelhttp.NewTransport(next)
	})
	if err != nil {
		return fmt.Errorf("building the catalog client: %w", err)
	}

	if err := controller.IndexFields(ctx, mgr); err != nil {
		return err
	}

	if err := register(mgr, doors, cfg.Recheck, scope); err != nil {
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

// scopeOf is what each watched namespace may declare: cfg.Watch, with the operator's own namespace allowed every id
// where Watch gives it no lists.
func scopeOf(cfg Config) controller.Scope {
	scope := make(controller.Scope, len(cfg.Watch)+1)
	maps.Copy(scope, cfg.Watch)

	if _, listed := scope[cfg.Namespace]; !listed {
		scope[cfg.Namespace] = controller.Declarable{Projects: []string{"*"}, Warehouses: []string{"*"}}
	}

	return scope
}

// register adds a reconciler of each kind the operator declares to the manager, every one calling doors, reading what
// it declares again after recheck, and admitting of each namespace only what scope lets it declare.
func register(mgr ctrl.Manager, doors *catalog.Client, recheck time.Duration, scope controller.Scope) error {
	events := mgr.GetEventRecorder("rask-operator")
	reconcilers := []interface{ SetupWithManager(ctrl.Manager) error }{
		&controller.LakehouseProjectReconciler{Client: mgr.GetClient(), Catalog: doors, Events: events, Recheck: recheck, Scope: scope},
		&controller.LakehouseWarehouseReconciler{Client: mgr.GetClient(), Catalog: doors, Events: events, Recheck: recheck, Scope: scope},
		&controller.LakehouseRoleReconciler{Client: mgr.GetClient(), Catalog: doors, Events: events, Recheck: recheck, Scope: scope},
		&controller.LakehouseGrantReconciler{Client: mgr.GetClient(), Catalog: doors, Events: events, Recheck: recheck, Scope: scope},
	}

	for _, r := range reconcilers {
		if err := r.SetupWithManager(mgr); err != nil {
			return err
		}
	}

	return nil
}
