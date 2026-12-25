package controller

import (
	"context"
	"errors"
	"slices"
	"testing"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"rask.dev/operator/internal/catalog"
)

func TestTheSpanOfAReconcileNamesItsFailureAndQuotesNothingOfIt(t *testing.T) {
	t.Parallel()

	stale := apierrors.NewConflict(schema.GroupResource{Resource: "lakehouseprojects"}, "one", errors.New("stale"))

	tests := []struct {
		name   string
		err    error
		panics bool
		want   string
	}{
		{name: "asked for again without an error"},
		{
			name: "no answer, which could not be written to the status",
			err:  errors.Join(stale, catalog.ErrUnavailable),
			want: "CatalogUnavailable",
		},
		{name: "an answer outside the document", err: catalog.ErrUnexpectedAnswer, want: "CatalogUnexpectedAnswer"},
		{name: "a refusal of the Kubernetes API", err: stale, want: "Conflict"},
		{name: "any other error", err: context.DeadlineExceeded, want: "context.deadlineExceededError"},
		{name: "a panic, which goes on", panics: true, want: "panic"},
	}

	spans := tracetest.NewInMemoryExporter()
	otel.SetTracerProvider(sdktrace.NewTracerProvider(sdktrace.WithSyncer(spans)))

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()

			reconciler := traced("LakehouseProject", reconcile.Func(func(context.Context, ctrl.Request) (ctrl.Result, error) {
				if tt.panics {
					panic("what a request sent")
				}

				return ctrl.Result{RequeueAfter: time.Minute}, tt.err
			}))

			panicked := func() (panicked bool) {
				defer func() { panicked = recover() != nil }()

				request := ctrl.Request{NamespacedName: types.NamespacedName{Namespace: "team", Name: tt.name}}

				again, err := reconciler.Reconcile(t.Context(), request)
				if !errors.Is(err, tt.err) || again.RequeueAfter != time.Minute {
					t.Errorf("answered %v and %v, want what the reconciler answered", again, err)
				}

				return false
			}()
			if panicked != tt.panics {
				t.Errorf("panicked is %t, want %t", panicked, tt.panics)
			}

			want := sdktrace.Status{}
			if tt.want != "" {
				want = sdktrace.Status{Code: codes.Error, Description: tt.want}
			}

			for _, span := range spans.GetSpans() {
				// NewSet sorts what it is given, and the cases share the exporter's spans.
				said := attribute.NewSet(slices.Clone(span.Attributes)...)
				if name, _ := said.Value(NameAttribute); name.AsString() != tt.name {
					continue
				}

				if failure, _ := said.Value("error.type"); span.Status != want || failure.AsString() != tt.want {
					t.Errorf("status %+v and error.type %q, want %+v and %q", span.Status, failure.AsString(), want, tt.want)
				}

				if len(span.Events) != 0 {
					t.Errorf("events %+v, want none", span.Events)
				}

				return
			}

			t.Error("the reconcile left no span")
		})
	}
}
