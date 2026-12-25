package controller

import (
	"context"
	"errors"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	semconv "go.opentelemetry.io/otel/semconv/v1.45.0"
	"go.opentelemetry.io/otel/trace"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"rask.dev/operator/internal/catalog"
)

// NameAttribute is the reconciled resource's name on its span, beside KindAttribute and its namespace.
const NameAttribute = "rask.operator.resource.name"

// traced runs each of next's reconciles of a kind resource in one span, the parent of the catalog calls it makes.
func traced(kind string, next reconcile.Reconciler) reconcile.Reconciler {
	tracer := otel.Tracer("rask.operator")

	return reconcile.Func(func(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
		ctx, span := tracer.Start(ctx, "reconcile "+kind, trace.WithAttributes(
			attribute.String(KindAttribute, kind),
			semconv.K8SNamespaceName(req.Namespace),
			attribute.String(NameAttribute, req.Name),
		))

		// It stays "panic" where the reconcile never returns.
		failure := "panic"

		// End is not deferred by itself, because it would then write a panic's text to the span (SDK 1.48.0).
		defer func() {
			if failure != "" {
				span.SetAttributes(semconv.ErrorTypeKey.String(failure))
				span.SetStatus(codes.Error, failure)
			}

			span.End()
		}()

		result, err := next.Reconcile(ctx, req)
		failure = failureOf(err)

		return result, err
	})
}

// failureOf names what failed a reconcile, and is empty where nothing did. It never gives the error's text, which may
// carry what a request sent. The catalog's failure comes first, since it may be joined with that of writing it to the
// resource's status.
func failureOf(err error) string {
	switch {
	case err == nil:
		return ""
	case errors.Is(err, catalog.ErrUnavailable):
		return "CatalogUnavailable"
	case errors.Is(err, catalog.ErrUnexpectedAnswer):
		return "CatalogUnexpectedAnswer"
	}

	if reason := apierrors.ReasonForError(err); reason != metav1.StatusReasonUnknown {
		return string(reason)
	}

	return semconv.ErrorType(err).Value.AsString()
}
