//go:build lane

package lane

import (
	"maps"
	"slices"
	"testing"
	"time"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	raskv1alpha1 "rask.dev/operator/api/v1alpha1"
	"rask.dev/operator/internal/controller"
)

// tracedKinds are the kinds of which a resource called name was reconciled in a trace of its own that holds a catalog
// call.
func tracedKinds(name string) []string {
	made := spans.GetSpans()
	reconciles := map[trace.SpanID]string{}

	for _, span := range made {
		said := attribute.NewSet(span.Attributes...)
		if resource, _ := said.Value(controller.NameAttribute); resource.AsString() == name && !span.Parent.IsValid() {
			kind, _ := said.Value(controller.KindAttribute)
			reconciles[span.SpanContext.SpanID()] = kind.AsString()
		}
	}

	kinds := map[string]bool{}

	for _, span := range made {
		if kind, ok := reconciles[span.Parent.SpanID()]; ok && span.SpanKind == trace.SpanKindClient {
			kinds[kind] = true
		}
	}

	return slices.Sorted(maps.Keys(kinds))
}

func TestEachReconcileIsOneTraceThatHoldsItsCatalogCalls(t *testing.T) {
	t.Parallel()

	const resource = "traced"

	declareProject(t, namespace, resource, "lane-traced")
	warehouseReady(t, applyWarehouse(t, namespace, resource, ofProject(resource, "lane-traced-wh")))
	roleReady(t, applyRole(t, namespace, resource, inProject(resource, "readers")))
	grantReady(t, applyGrant(t, namespace, resource, raskv1alpha1.LakehouseGrantSpec{
		Target: onProject(resource), Relation: "member", Principal: bob,
	}))

	// A span is exported when its reconcile returns, a moment after the status that the lines above wait for.
	want := []string{"LakehouseGrant", "LakehouseProject", "LakehouseRole", "LakehouseWarehouse"}
	got := tracedKinds(resource)

	for deadline := time.Now().Add(settle); !slices.Equal(got, want) && time.Now().Before(deadline); {
		time.Sleep(time.Second)

		got = tracedKinds(resource)
	}

	if !slices.Equal(got, want) {
		t.Errorf("a catalog call is part of a reconcile's trace for %v, want %v", got, want)
	}

	for _, span := range spans.GetSpans() {
		if span.SpanKind == trace.SpanKindClient && !span.Parent.IsValid() {
			t.Fatalf("the catalog call %q is a trace of its own", span.Name)
		}
	}
}
