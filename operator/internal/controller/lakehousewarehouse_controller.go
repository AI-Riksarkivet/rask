package controller

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog/doors"
)

// WarehouseFinalizer holds a resource until the operator has released or deleted the warehouse it declares.
const WarehouseFinalizer = "rask.dev/warehouse"

// WarehouseCatalog is the part of the catalog a warehouse's reconcile calls.
type WarehouseCatalog interface {
	ReadWarehouse(ctx context.Context, id string) (*doors.WarehouseResponse, error)
	CreateWarehouse(ctx context.Context, wanted catalog.Warehouse) error
	SetWarehouseActive(ctx context.Context, id string, active bool) error
	SetWarehouseProtection(ctx context.Context, id string, protected bool) error
	ReleaseWarehouse(ctx context.Context, id string) error
	DeleteWarehouse(ctx context.Context, id string) error
}

// LakehouseWarehouseReconciler makes the catalog hold each declared warehouse as declared, managed by git, in the
// project its own namespace's project resource declares.
type LakehouseWarehouseReconciler struct {
	client.Client
	Catalog WarehouseCatalog
	// Events records what the operator found and did on a resource, where `kubectl describe` shows it.
	Events events.EventRecorder
	// Recheck is how long after a reconcile the resource is read against the catalog again.
	Recheck time.Duration
}

// +kubebuilder:rbac:groups=rask.dev,resources=lakehousewarehouses,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehousewarehouses/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehousewarehouses/finalizers,verbs=update

// Reconcile makes the catalog hold the resource's warehouse as declared once its project's resource is Ready, or, once
// the resource is deleted, releases or deletes the warehouse as its deletion policy says, and writes to the resource's
// status what the catalog answered.
func (r *LakehouseWarehouseReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var warehouse raskv1alpha1.LakehouseWarehouse
	if err := r.Get(ctx, req.NamespacedName, &warehouse); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}

	others, err := r.declaring(ctx, warehouse.Spec.ID)
	if err != nil {
		return ctrl.Result{}, err
	}

	if holder := holderOf(&warehouse, others, WarehouseFinalizer); holder != nil {
		return r.declarations().yield(ctx, &warehouse, holder, warehouseObject(warehouse.Spec.ID), WarehouseFinalizer)
	}

	if !warehouse.DeletionTimestamp.IsZero() {
		return r.declarations().finish(ctx, &warehouse, others, successorOf(&warehouse), r.ending(&warehouse))
	}

	project, err := r.project(ctx, &warehouse)
	if err != nil {
		return ctrl.Result{}, err
	}

	if project == nil {
		return ctrl.Result{RequeueAfter: r.Recheck}, nil
	}

	if err := r.declarations().hold(ctx, &warehouse, WarehouseFinalizer); err != nil {
		return ctrl.Result{}, err
	}

	return r.converge(ctx, &warehouse, project.Spec.ID)
}

// declarations is the reconciler's share of what every declaring resource's reconcile does.
func (r *LakehouseWarehouseReconciler) declarations() declarations {
	return declarations{client: r.Client, events: r.Events, recheck: r.Recheck}
}

// warehouseObject names warehouse id in a status message.
func warehouseObject(id string) string {
	return fmt.Sprintf("warehouse %q", id)
}

// declaring are the resources the operator watches that declare warehouse id.
func (r *LakehouseWarehouseReconciler) declaring(ctx context.Context, id string) ([]client.Object, error) {
	var listed raskv1alpha1.LakehouseWarehouseList
	if err := r.List(ctx, &listed, client.MatchingFields{idField: id}); err != nil {
		return nil, fmt.Errorf("listing the resources that declare warehouse %q: %w", id, err)
	}

	return objects(listed.Items), nil
}

// project is the Ready project resource the warehouse names in its own namespace, or nil, with the resource marked
// Waiting, where that resource is missing, not Ready for its generation, or being deleted. Only a resource in the
// warehouse's namespace is read, so a team attaches a warehouse only to a project it declares itself.
func (r *LakehouseWarehouseReconciler) project(ctx context.Context, warehouse *raskv1alpha1.LakehouseWarehouse) (*raskv1alpha1.LakehouseProject, error) {
	name := warehouse.Spec.ProjectRef.Name

	var project raskv1alpha1.LakehouseProject

	err := r.Get(ctx, client.ObjectKey{Namespace: warehouse.Namespace, Name: name}, &project)
	if err != nil && !apierrors.IsNotFound(err) {
		return nil, fmt.Errorf("reading the project resource %s/%s: %w", warehouse.Namespace, name, err)
	}

	reason := ReasonProjectReady
	message := fmt.Sprintf("the project resource %q is Ready", name)

	switch {
	case apierrors.IsNotFound(err):
		reason, message = ReasonProjectMissing, fmt.Sprintf("no project resource %q stands in namespace %s", name, warehouse.Namespace)
	case !project.DeletionTimestamp.IsZero():
		reason, message = ReasonProjectNotReady, fmt.Sprintf("the project resource %q is being deleted", name)
	case !wasReady(&project):
		reason, message = ReasonProjectNotReady, fmt.Sprintf("the project resource %q is not Ready", name)
	}

	waiting := reason != ReasonProjectReady
	generation := warehouse.Generation

	if err := r.declarations().writeStatus(ctx, warehouse, func(status *raskv1alpha1.DeclarationStatus) {
		state := metav1.ConditionFalse
		if waiting {
			state = metav1.ConditionTrue

			meta.SetStatusCondition(&status.Conditions, metav1.Condition{
				Type: ConditionReady, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: ReasonWaiting,
				Message: "waiting: " + message,
			})
		}

		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: ConditionWaiting, Status: state, ObservedGeneration: generation, Reason: reason, Message: message,
		})
	}); err != nil {
		return nil, err
	}

	if waiting {
		return nil, nil
	}

	return &project, nil
}

// converge makes the catalog hold the warehouse as declared, in project: made where it is absent, adopted where the
// resource says so, its protection and delete profile set by the declared create, and its active state by its own door,
// with a difference found behind the declaration reported first. A project or bucket the catalog holds otherwise is
// declared again, which the catalog refuses with its reason: a warehouse keeps its project and its bucket.
func (r *LakehouseWarehouseReconciler) converge(ctx context.Context, warehouse *raskv1alpha1.LakehouseWarehouse, project string) (ctrl.Result, error) {
	wanted := wantedWarehouse(warehouse.Spec, project)
	object := warehouseObject(wanted.ID)

	record, err := r.Catalog.ReadWarehouse(ctx, wanted.ID)
	made := false

	if errors.Is(err, catalog.ErrNotFound) {
		if err = r.Catalog.CreateWarehouse(ctx, wanted); err == nil {
			made = true
			record, err = r.Catalog.ReadWarehouse(ctx, wanted.ID)
		}
	}

	if catalog.NotDeclaredByGit(err) {
		return r.declarations().notAdopted(ctx, warehouse, object)
	}

	if err != nil {
		return r.declarations().answered(ctx, warehouse, object, err)
	}

	differs := warehouseDifferences(warehouse.Spec, project, record)
	if differs.none() {
		return r.declarations().answered(ctx, warehouse, object, nil)
	}

	if !made && wasReady(warehouse) {
		if err := r.declarations().drifted(ctx, warehouse, differs.String()); err != nil {
			return ctrl.Result{}, err
		}
	}

	return r.declarations().answered(ctx, warehouse, object, r.correct(ctx, wanted, warehouse.Spec.Active, differs))
}

// correct makes the catalog hold what differs as declared, active as active says.
func (r *LakehouseWarehouseReconciler) correct(ctx context.Context, wanted catalog.Warehouse, active bool, differs warehouseDifference) error {
	if differs.declared() {
		if err := r.Catalog.CreateWarehouse(ctx, wanted); err != nil {
			return err
		}
	}

	if differs.active != nil {
		return r.Catalog.SetWarehouseActive(ctx, wanted.ID, active)
	}

	return nil
}

// successorOf says whether another resource declares the same warehouse as warehouse: in its namespace, of the same
// project resource, on the same bucket. A resource elsewhere naming the id declares another project's warehouse, which
// the catalog refuses it, so the warehouse is never left git's for it.
func successorOf(warehouse *raskv1alpha1.LakehouseWarehouse) func(client.Object) bool {
	return func(o client.Object) bool {
		other, ok := o.(*raskv1alpha1.LakehouseWarehouse)

		return ok && other.Namespace == warehouse.Namespace && other.Spec.ProjectRef == warehouse.Spec.ProjectRef &&
			other.Spec.Bucket == warehouse.Spec.Bucket
	}
}

// ending ends warehouse's warehouse, as its deletion policy says, and only where the catalog holds it in the project
// its namespace's project resource declares and holds, on its declared bucket: judged from what git declares, never
// from what an earlier reconcile wrote, so a resource whose id names another project's warehouse ends nothing. A delete
// sends no cascade, force or purge, so the catalog deletes only an empty warehouse and keeps its bucket.
func (r *LakehouseWarehouseReconciler) ending(warehouse *raskv1alpha1.LakehouseWarehouse) ending {
	id := warehouse.Spec.ID

	return ending{
		object:    warehouseObject(id),
		finalizer: WarehouseFinalizer,
		deleting:  warehouse.Spec.DeletionPolicy == raskv1alpha1.DeletionPolicyDelete,
		protected: warehouse.Spec.Protected,
		held: func(ctx context.Context) (bool, error) {
			project, err := r.heldProject(ctx, warehouse)
			if err != nil {
				return false, err
			}

			record, err := r.Catalog.ReadWarehouse(ctx, id)
			if err != nil {
				return false, err
			}

			if record.Project != project || record.Bucket != warehouse.Spec.Bucket {
				return false, errNotHeld
			}

			return record.Protected != nil && *record.Protected, nil
		},
		release:   func(ctx context.Context) error { return r.Catalog.ReleaseWarehouse(ctx, id) },
		unprotect: func(ctx context.Context) error { return r.Catalog.SetWarehouseProtection(ctx, id, false) },
		remove:    func(ctx context.Context) error { return r.Catalog.DeleteWarehouse(ctx, id) },
	}
}

// heldProject is the project id the warehouse's project resource declares, where that resource stands in the
// warehouse's namespace and holds its id: the project a warehouse this resource declares stands in. A project resource is
// not removed while a warehouse resource names it, and its id is fixed, so this is the project the warehouse was made in.
func (r *LakehouseWarehouseReconciler) heldProject(ctx context.Context, warehouse *raskv1alpha1.LakehouseWarehouse) (string, error) {
	var project raskv1alpha1.LakehouseProject

	key := client.ObjectKey{Namespace: warehouse.Namespace, Name: warehouse.Spec.ProjectRef.Name}
	if err := r.Get(ctx, key, &project); err != nil {
		if apierrors.IsNotFound(err) {
			return "", errNotHeld
		}

		return "", fmt.Errorf("reading the project resource %s: %w", key, err)
	}

	var declaring raskv1alpha1.LakehouseProjectList
	if err := r.List(ctx, &declaring, client.MatchingFields{idField: project.Spec.ID}); err != nil {
		return "", fmt.Errorf("listing the resources that declare project %q: %w", project.Spec.ID, err)
	}

	if holderOf(&project, objects(declaring.Items), ProjectFinalizer) != nil {
		return "", errNotHeld
	}

	return project.Spec.ID, nil
}

// wantedWarehouse is the declared create of a warehouse resource's spec in project. An absent delete profile is sent as
// the estate's, so a profile git stops declaring is cleared rather than left as it stands.
func wantedWarehouse(spec raskv1alpha1.LakehouseWarehouseSpec, project string) catalog.Warehouse {
	profile := doors.DeleteProfile{Mode: doors.Estate}
	if declared := spec.DeleteProfile; declared != nil {
		profile.Mode = doors.DeleteMode(declared.Mode)

		if declared.GraceDays != nil {
			days := float32(*declared.GraceDays)
			profile.GraceDays = &days
		}
	}

	return catalog.Warehouse{
		ID: spec.ID, Project: project, Bucket: spec.Bucket, Protected: spec.Protected, Profile: profile, Adopt: spec.Adopt,
	}
}

// warehouseDifference is what the catalog holds of a warehouse otherwise than the resource declares.
type warehouseDifference struct {
	// Each field is what the catalog holds, set only where it is not what the resource declares.
	project, bucket, profile string
	protected, active        *bool
}

// warehouseDifferences compares the catalog's record of a warehouse with its declaration in project.
func warehouseDifferences(spec raskv1alpha1.LakehouseWarehouseSpec, project string, record *doors.WarehouseResponse) warehouseDifference {
	var differs warehouseDifference

	if record.Project != project {
		differs.project = record.Project
	}

	if record.Bucket != spec.Bucket {
		differs.bucket = record.Bucket
	}

	declared := wantedWarehouse(spec, project).Profile
	if held := profileOf(record.DeleteProfile); held != profileOf(&declared) {
		differs.profile = held
	}

	if protected := record.Protected != nil && *record.Protected; protected != spec.Protected {
		differs.protected = &protected
	}

	if active := record.Status == doors.Active; active != spec.Active {
		differs.active = &active
	}

	return differs
}

// profileOf spells a delete profile for comparison and for a status message; none is the estate's.
func profileOf(profile *doors.DeleteProfile) string {
	if profile == nil || profile.Mode == doors.Estate {
		return string(doors.Estate)
	}

	if profile.GraceDays != nil {
		return fmt.Sprintf("%s for %g days", profile.Mode, *profile.GraceDays)
	}

	return string(profile.Mode)
}

func (d warehouseDifference) none() bool {
	return !d.declared() && d.active == nil
}

// declared says whether the difference is one the declared create converges on, or refuses with its reason.
func (d warehouseDifference) declared() bool {
	return d.project != "" || d.bucket != "" || d.profile != "" || d.protected != nil
}

func (d warehouseDifference) String() string {
	var parts []string
	if d.project != "" {
		parts = append(parts, "held in project "+d.project)
	}

	if d.bucket != "" {
		parts = append(parts, "held on bucket "+d.bucket)
	}

	if d.profile != "" {
		parts = append(parts, "held with delete profile "+d.profile)
	}

	if d.protected != nil {
		parts = append(parts, fmt.Sprintf("held with protected: %t", *d.protected))
	}

	if d.active != nil {
		parts = append(parts, fmt.Sprintf("held with active: %t", *d.active))
	}

	return strings.Join(parts, "; ")
}

// SetupWithManager registers the reconciler for LakehouseWarehouse: a resource is reconciled when its spec changes or
// its deletion starts, the others declaring its id when one is made or removed, and every warehouse naming a project
// resource when that resource changes, so a warehouse waiting for its project goes on once the project is Ready.
func (r *LakehouseWarehouseReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if err := ctrl.NewControllerManagedBy(mgr).
		For(&raskv1alpha1.LakehouseWarehouse{}, builder.WithPredicates(predicate.Or[client.Object](predicate.GenerationChangedPredicate{}, deletionStarted()))).
		Watches(&raskv1alpha1.LakehouseWarehouse{}, handler.EnqueueRequestsFromMapFunc(r.sameID),
			builder.WithPredicates(arrivedOrGone())).
		Watches(&raskv1alpha1.LakehouseProject{}, handler.EnqueueRequestsFromMapFunc(r.ofProject),
			builder.WithPredicates(readinessChanged())).
		Named("lakehousewarehouse").
		Complete(r); err != nil {
		return fmt.Errorf("registering the warehouse controller: %w", err)
	}

	return nil
}

// sameID are the other resources that declare the warehouse o declares.
func (r *LakehouseWarehouseReconciler) sameID(ctx context.Context, o client.Object) []reconcile.Request {
	warehouse, ok := o.(*raskv1alpha1.LakehouseWarehouse)
	if !ok {
		return nil
	}

	others, err := r.declaring(ctx, warehouse.Spec.ID)
	if err != nil {
		// A map function has no error to return: the others are reconciled again on their recheck.
		logf.FromContext(ctx).Error(err, "the resources declaring a warehouse could not be listed", "warehouse", warehouse.Spec.ID)

		return nil
	}

	return requestsFor(others, warehouse)
}

// ofProject are the warehouse resources that name the project resource o, in its namespace.
func (r *LakehouseWarehouseReconciler) ofProject(ctx context.Context, o client.Object) []reconcile.Request {
	var listed raskv1alpha1.LakehouseWarehouseList
	if err := r.List(ctx, &listed, client.InNamespace(o.GetNamespace()), client.MatchingFields{projectRefField: o.GetName()}); err != nil {
		// A map function has no error to return: the warehouses are reconciled again on their recheck.
		logf.FromContext(ctx).Error(err, "the warehouses naming a project resource could not be listed", "project", o.GetName())

		return nil
	}

	requests := make([]reconcile.Request, 0, len(listed.Items))
	for i := range listed.Items {
		requests = append(requests, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(&listed.Items[i])})
	}

	return requests
}

// readinessChanged admits a project resource's arrival and removal, and an update that changes whether it is Ready or
// starts its deletion: what moves a warehouse naming it in or out of waiting.
func readinessChanged() predicate.Funcs {
	return predicate.Funcs{
		CreateFunc:  func(event.CreateEvent) bool { return true },
		DeleteFunc:  func(event.DeleteEvent) bool { return true },
		GenericFunc: func(event.GenericEvent) bool { return false },
		UpdateFunc: func(e event.UpdateEvent) bool {
			old, okOld := e.ObjectOld.(*raskv1alpha1.LakehouseProject)
			changed, okNew := e.ObjectNew.(*raskv1alpha1.LakehouseProject)

			if !okOld || !okNew {
				return false
			}

			return wasReady(old) != wasReady(changed) || old.DeletionTimestamp.IsZero() != changed.DeletionTimestamp.IsZero()
		},
	}
}
