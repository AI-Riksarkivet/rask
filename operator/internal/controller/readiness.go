package controller

import (
	"context"
	"fmt"
	"strconv"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	raskv1alpha1 "rask.dev/operator/api/v1alpha1"
)

// ResourcesMetric is how many resources of each kind (KindAttribute) are Ready for their generation or not
// (ReadyAttribute), zeros included.
const ResourcesMetric = "rask.operator.resources"

// The attributes of ResourcesMetric.
const (
	KindAttribute = "rask.operator.kind"
	// ReadyAttribute is "true" or "false" as text: GreptimeDB 1.1.1 drops a boolean attribute, and the two counts of a
	// kind then overwrite each other.
	ReadyAttribute = "rask.operator.ready"
)

// ObserveReadiness reports ResourcesMetric on meter from mgr's cache. Only the elected replica reports, since each
// would report the same resources.
func ObserveReadiness(mgr ctrl.Manager, meter metric.Meter) error {
	_, err := meter.Int64ObservableGauge(ResourcesMetric,
		metric.WithUnit("{resource}"),
		metric.WithDescription("The lakehouse resources the operator watches, by kind and by whether each is Ready."),
		metric.WithInt64Callback(func(ctx context.Context, observer metric.Int64Observer) error {
			select {
			case <-mgr.Elected():
				return observeReadiness(ctx, mgr.GetClient(), observer)
			default:
				return nil
			}
		}))
	if err != nil {
		return fmt.Errorf("registering %s: %w", ResourcesMetric, err)
	}

	return nil
}

func observeReadiness(ctx context.Context, reader client.Reader, observer metric.Int64Observer) error {
	var (
		projects   raskv1alpha1.LakehouseProjectList
		warehouses raskv1alpha1.LakehouseWarehouseList
		roles      raskv1alpha1.LakehouseRoleList
		grants     raskv1alpha1.LakehouseGrantList
	)

	for _, listed := range []client.ObjectList{&projects, &warehouses, &roles, &grants} {
		if err := reader.List(ctx, listed); err != nil {
			return fmt.Errorf("counting the resources by readiness: %w", err)
		}
	}

	for kind, resources := range map[string][]client.Object{
		"LakehouseProject":   objects(projects.Items),
		"LakehouseWarehouse": objects(warehouses.Items),
		"LakehouseRole":      objects(roles.Items),
		"LakehouseGrant":     objects(grants.Items),
	} {
		count := map[bool]int64{}

		for _, o := range resources {
			resource, ok := o.(declaring)
			if !ok {
				return fmt.Errorf("%w: a %s that declares nothing", errNotAResource, kind)
			}

			count[wasReady(resource)]++
		}

		for _, ready := range []bool{true, false} {
			attributes := metric.WithAttributes(attribute.String(KindAttribute, kind),
				attribute.String(ReadyAttribute, strconv.FormatBool(ready)))
			observer.Observe(count[ready], attributes)
		}
	}

	return nil
}
