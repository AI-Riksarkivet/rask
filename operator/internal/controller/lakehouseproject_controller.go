// Package controller reconciles the lakehouse's resources with the catalog, through its doors only.
package controller

import (
	"context"
	"errors"
	"fmt"
	"time"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog/doors"
)

// ConditionReady says whether the catalog holds the object as the resource declares it.
const ConditionReady = "Ready"

// The reasons a Ready condition carries.
const (
	// ReasonDeclared: the catalog's read door answered the object as declared.
	ReasonDeclared = "Declared"
	// ReasonRefused: a door refused the change; the message is the catalog's problem type and detail.
	ReasonRefused = "Refused"
	// ReasonNotAsDeclared: the catalog's read door answers the object otherwise than the resource declares it.
	ReasonNotAsDeclared = "NotAsDeclared"
	// ReasonCatalogUnreachable: the catalog gave no answer about the request: none at all, a failure, a shed request, a
	// token it did not take, or one its document does not describe.
	ReasonCatalogUnreachable = "CatalogUnreachable"
)

// ProjectCatalog is the part of the catalog a project's reconcile calls.
type ProjectCatalog interface {
	DeclareProject(ctx context.Context, id string) (*doors.ProjectResponse, error)
}

// LakehouseProjectReconciler makes the catalog hold each declared project, managed by git.
type LakehouseProjectReconciler struct {
	client.Client
	Catalog ProjectCatalog
	// Recheck is how long after a reconcile the resource is read against the catalog again, so a refusal that a later
	// grant would lift, and a change made behind the declaration, are seen without a change to the resource.
	Recheck time.Duration
}

// +kubebuilder:rbac:groups=rask.dev,resources=lakehouseprojects,verbs=get;list;watch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehouseprojects/status,verbs=get;update;patch

// Reconcile reads the resource's project at the catalog's read door, declares it at the create door where the read door
// holds none, and writes to the resource's status whether the catalog holds it as declared.
func (r *LakehouseProjectReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var project raskv1alpha1.LakehouseProject
	if err := r.Get(ctx, req.NamespacedName, &project); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}

	_, declareErr := r.Catalog.DeclareProject(ctx, project.Spec.ID)
	ready := readyCondition(project.Spec.ID, project.Generation, declareErr)

	before := project.DeepCopy()
	meta.SetStatusCondition(&project.Status.Conditions, ready)

	project.Status.ObservedGeneration = project.Generation
	if err := r.Status().Patch(ctx, &project, client.MergeFrom(before)); err != nil {
		return ctrl.Result{}, fmt.Errorf("writing the status of %s: %w", req.NamespacedName, err)
	}

	if ready.Reason == ReasonCatalogUnreachable {
		// Retried with the controller's backoff: the catalog may be starting, or the network may be down.
		return ctrl.Result{}, declareErr
	}

	return ctrl.Result{RequeueAfter: r.Recheck}, nil
}

// readyCondition is the Ready condition the catalog's answer amounts to.
func readyCondition(id string, generation int64, declareErr error) metav1.Condition {
	ready := metav1.Condition{Type: ConditionReady, ObservedGeneration: generation}
	if declareErr == nil {
		ready.Status = metav1.ConditionTrue
		ready.Reason = ReasonDeclared
		ready.Message = fmt.Sprintf("the catalog holds project %q, managed by git", id)

		return ready
	}

	ready.Status = metav1.ConditionFalse
	if problem, ok := errors.AsType[*catalog.ProblemError](declareErr); ok {
		ready.Reason = ReasonRefused
		ready.Message = problem.Type + ": " + problem.Detail

		return ready
	}

	if differs, ok := errors.AsType[*catalog.NotAsDeclaredError](declareErr); ok {
		ready.Reason = ReasonNotAsDeclared
		ready.Message = differs.Error()

		return ready
	}

	ready.Reason = ReasonCatalogUnreachable
	ready.Message = declareErr.Error()

	return ready
}

// SetupWithManager registers the reconciler for LakehouseProject.
func (r *LakehouseProjectReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if err := ctrl.NewControllerManagedBy(mgr).
		For(&raskv1alpha1.LakehouseProject{}, builder.WithPredicates(predicate.GenerationChangedPredicate{})).
		Named("lakehouseproject").
		Complete(r); err != nil {
		return fmt.Errorf("registering the project controller: %w", err)
	}

	return nil
}
