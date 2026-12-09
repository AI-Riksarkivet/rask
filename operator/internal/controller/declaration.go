package controller

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"slices"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog"
)

// The condition types a declaring resource's status carries.
const (
	// ConditionReady says whether the catalog holds the object as the resource declares it.
	ConditionReady = "Ready"
	// ConditionConflict says the resource changes nothing, because another resource declares its id or an object of
	// its id stands that git does not declare.
	ConditionConflict = "Conflict"
	// ConditionDrifted says what the last reconcile found changed behind the declaration: set before the correction,
	// cleared once it is made.
	ConditionDrifted = "Drifted"
	// ConditionWaiting says the resource changes nothing yet, because the project resource it names is missing from its
	// namespace or not Ready.
	ConditionWaiting = "Waiting"
)

// The reasons the conditions carry.
const (
	// ReasonDeclared: the catalog holds the object as declared.
	ReasonDeclared = "Declared"
	// ReasonRefused: a door refused the change; the message is the catalog's problem type and detail.
	ReasonRefused = "Refused"
	// ReasonCatalogUnreachable: the catalog gave no answer about the request: none at all, a failure, a shed request, a
	// token it did not take, or one its document does not describe.
	ReasonCatalogUnreachable = "CatalogUnreachable"
	// ReasonNotFound: the catalog answered, mid-reconcile, that it holds no object of the id that is git's; the next
	// reconcile reads it again and makes, or reports, what stands.
	ReasonNotFound = "NotFound"
	// ReasonConflict: Ready is false because the Conflict condition holds.
	ReasonConflict = "Conflict"
	// ReasonDeclaredElsewhere: an older resource declares the same id.
	ReasonDeclaredElsewhere = "DeclaredElsewhere"
	// ReasonNotDeclaredByGit: an object of the id stands that git does not declare, and the resource does not adopt it.
	ReasonNotDeclaredByGit = "NotDeclaredByGit"
	// ReasonNone: no conflict.
	ReasonNone = "None"
	// ReasonFound: a difference behind the declaration was found and is being corrected.
	ReasonFound = "Found"
	// ReasonCorrected: the difference the message names was corrected.
	ReasonCorrected = "Corrected"
	// ReasonAsDeclared: no reconcile has found a difference behind the declaration.
	ReasonAsDeclared = "AsDeclared"
	// ReasonWaiting: Ready is false because the Waiting condition holds.
	ReasonWaiting = "Waiting"
	// ReasonProjectMissing: no project resource of the name the resource gives stands in its namespace.
	ReasonProjectMissing = "ProjectMissing"
	// ReasonProjectNotReady: the project resource the resource names is not Ready, or is being deleted.
	ReasonProjectNotReady = "ProjectNotReady"
	// ReasonProjectReady: the project resource the resource names is Ready.
	ReasonProjectReady = "ProjectReady"
	// ReasonDependentsRemain: a deleted project resource waits for the warehouse and role resources that name it.
	ReasonDependentsRemain = "DependentsRemain"
	// ReasonWarehouseMissing: no warehouse resource of the name the resource gives stands in its namespace.
	ReasonWarehouseMissing = "WarehouseMissing"
	// ReasonWarehouseNotReady: the warehouse resource the resource names is not Ready, or is being deleted.
	ReasonWarehouseNotReady = "WarehouseNotReady"
	// ReasonRoleMissing: no role resource of the name the resource gives stands in its namespace.
	ReasonRoleMissing = "RoleMissing"
	// ReasonRoleNotReady: the role resource the resource names is not Ready, or is being deleted.
	ReasonRoleNotReady = "RoleNotReady"
	// ReasonNamespaceMissing: the catalog holds no namespace of the path the grant names; the grant is made once it does.
	ReasonNamespaceMissing = "NamespaceMissing"
	// ReasonResolved: everything the grant names stands, and the catalog was asked for it.
	ReasonResolved = "Resolved"
)

// referent is a kind of resource another resource names, and the reasons that one waits for it: missing, and not Ready.
type referent struct {
	kind, missing, notReady string
}

// The kinds of resource another names.
var (
	projectReferent   = referent{"project", ReasonProjectMissing, ReasonProjectNotReady}
	warehouseReferent = referent{"warehouse", ReasonWarehouseMissing, ReasonWarehouseNotReady}
	roleReferent      = referent{"role", ReasonRoleMissing, ReasonRoleNotReady}
)

// wait is why a resource changes nothing yet: a reason and a message, or none.
type wait struct {
	reason, message string
}

// none says the resource waits for nothing.
func (w wait) none() bool { return w.reason == "" }

// declaring is a resource that declares one object in the catalog, and the status the operator writes on it.
type declaring interface {
	client.Object
	Declared() *raskv1alpha1.DeclarationStatus
}

// declarations is what every reconciler of a declaring resource shares: the API server, the events it records, and how
// long after a reconcile a resource is read against the catalog again.
type declarations struct {
	client  client.Client
	events  events.EventRecorder
	recheck time.Duration
}

// holderOf is the resource that holds the id resource declares, among the resources declaring it, where that is
// another. A resource carrying finalizer already holds it and keeps it, so one applied in the same second as the holder
// never takes over after the holder has acted; among the rest the oldest holds it, by creation and then by namespace and
// name.
func holderOf(resource client.Object, others []client.Object, finalizer string) client.Object {
	if len(others) == 0 {
		return nil
	}

	first := slices.MinFunc(others, func(a, b client.Object) int {
		held := func(o client.Object) int {
			if controllerutil.ContainsFinalizer(o, finalizer) {
				return 0
			}

			return 1
		}
		if c := cmp.Compare(held(a), held(b)); c != 0 {
			return c
		}

		if c := a.GetCreationTimestamp().Compare(b.GetCreationTimestamp().Time); c != 0 {
			return c
		}

		return cmp.Or(cmp.Compare(a.GetNamespace(), b.GetNamespace()), cmp.Compare(a.GetName(), b.GetName()))
	})
	if first.GetUID() == resource.GetUID() {
		return nil
	}

	return first
}

// yield leaves the object to the resource that holds its id: this one reports the conflict and acts on nothing, and
// once deleted it goes without a call to the catalog.
func (d declarations) yield(ctx context.Context, resource declaring, holder client.Object, object, finalizer string) (ctrl.Result, error) {
	if !resource.GetDeletionTimestamp().IsZero() {
		return ctrl.Result{}, d.letGo(ctx, resource, finalizer)
	}

	message := fmt.Sprintf("%s is declared by %s/%s, which holds it; this resource changes nothing", object, holder.GetNamespace(), holder.GetName())

	return ctrl.Result{RequeueAfter: d.recheck}, d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		conflict(status, resource.GetGeneration(), ReasonDeclaredElsewhere, message)
	})
}

// notAdopted reports an object that stands and git does not declare, which the resource does not adopt.
func (d declarations) notAdopted(ctx context.Context, resource declaring, object string) (ctrl.Result, error) {
	message := object + " stands and git does not declare it; set adopt: true to take it over"

	return ctrl.Result{RequeueAfter: d.recheck}, d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		conflict(status, resource.GetGeneration(), ReasonNotDeclaredByGit, message)
	})
}

// drifted records a difference found behind the declaration, before it is corrected: a Warning event and the Drifted
// condition, both naming it.
func (d declarations) drifted(ctx context.Context, resource declaring, differs string) error {
	d.events.Eventf(resource, nil, corev1.EventTypeWarning, ConditionDrifted, "Correct", "the catalog differed from the declaration: %s", differs)

	return d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		setDrifted(status, resource.GetGeneration(), metav1.ConditionTrue, ReasonFound, differs)
	})
}

// answered writes the catalog's answer about object to the resource's status and says when to read it again: on the
// controller's backoff when the catalog gave no answer, and on the recheck otherwise. A Drifted condition still set is
// cleared once the catalog holds the object as declared, by whichever reconcile made the correction.
//
// also changes the status in the same write, where the reconcile has more to record.
func (d declarations) answered(ctx context.Context, resource declaring, object string, answer error, also ...func()) (ctrl.Result, error) {
	generation := resource.GetGeneration()
	ready := readyCondition(object, generation, answer)

	if err := d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		meta.SetStatusCondition(&status.Conditions, ready)
		noConflict(status, generation)

		switch drifted := meta.FindStatusCondition(status.Conditions, ConditionDrifted); {
		case drifted == nil:
			setDrifted(status, generation, metav1.ConditionFalse, ReasonAsDeclared, "no difference has been found behind the declaration")
		case drifted.Status == metav1.ConditionTrue && answer == nil:
			setDrifted(status, generation, metav1.ConditionFalse, ReasonCorrected, drifted.Message)
		}

		for _, change := range also {
			change()
		}
	}); err != nil {
		return ctrl.Result{}, err
	}

	if ready.Reason == ReasonCatalogUnreachable {
		// Retried with the controller's backoff: the catalog may be starting, or the network may be down.
		return ctrl.Result{}, answer
	}

	return ctrl.Result{RequeueAfter: d.recheck}, nil
}

// ending is how a deleted resource's object is ended at the catalog's doors, as its deletion policy says.
type ending struct {
	// object names it in a status message (`warehouse "a"`), and finalizer is the one the resource holds it by.
	object, finalizer string
	// deleting says the policy is Delete; otherwise it is Retain.
	deleting bool
	// protected is the declared protection: a Delete first clears a protection the declaration no longer sets, so a team
	// retires a protected object by unprotecting it in git, as the catalog's refusal tells it to.
	protected bool
	// held reads the object and answers whether it is protected, ErrNotFound where none of its id is git's, or
	// errNotHeld where the one that stands is not the object the resource declares.
	held func(context.Context) (bool, error)
	// release hands the object back to its doors; unprotect clears its protection; remove deletes it without force.
	release, unprotect, remove func(context.Context) error
}

// errNotHeld is an object that stands under the resource's id but is not the one the resource declares, which its
// deletion leaves as it stands.
var errNotHeld = errors.New("the object of this id is not the one the resource declares")

// end releases or deletes the object, once held has shown it to be the resource's own.
func (e ending) end(ctx context.Context) error {
	protected, err := e.held(ctx)
	if err != nil {
		return err
	}

	if !e.deleting {
		return e.release(ctx)
	}

	if protected && !e.protected {
		if err := e.unprotect(ctx); err != nil {
			return err
		}
	}

	return e.remove(ctx)
}

// finish ends the object of a deleted resource that holds it, and lets the resource go once the catalog has: an end the
// catalog refuses keeps the resource, with the refusal on its status, and is asked again on the recheck. An object a
// successor declares (another resource, not being deleted, for which succeeds holds) stays git's, untouched, for it to
// take; an object that is absent, or not the one the resource declares, is left as it stands.
func (d declarations) finish(
	ctx context.Context,
	resource declaring,
	others []client.Object,
	succeeds func(client.Object) bool,
	e ending,
) (ctrl.Result, error) {
	if !controllerutil.ContainsFinalizer(resource, e.finalizer) {
		return ctrl.Result{}, nil
	}

	if slices.ContainsFunc(others, func(other client.Object) bool {
		return other.GetUID() != resource.GetUID() && other.GetDeletionTimestamp().IsZero() && succeeds(other)
	}) {
		return ctrl.Result{}, d.letGo(ctx, resource, e.finalizer)
	}

	switch err := e.end(ctx); {
	case errors.Is(err, errNotHeld):
		d.events.Eventf(resource, nil, corev1.EventTypeNormal, "LeftAsItStands", "Release",
			"%s is not the one this resource declares, so its deletion leaves it as it stands", e.object)
	case err != nil && !errors.Is(err, catalog.ErrNotFound):
		return d.answered(ctx, resource, e.object, err)
	}

	return ctrl.Result{}, d.letGo(ctx, resource, e.finalizer)
}

// letGo drops the operator's finalizer, so the resource's deletion completes.
func (d declarations) letGo(ctx context.Context, resource client.Object, finalizer string) error {
	if !controllerutil.RemoveFinalizer(resource, finalizer) {
		return nil
	}

	if err := client.IgnoreNotFound(d.client.Update(ctx, resource)); err != nil {
		return fmt.Errorf("letting %s/%s go: %w", resource.GetNamespace(), resource.GetName(), err)
	}

	return nil
}

// hold adds the operator's finalizer, so the resource is not deleted before the object it declares is released or
// deleted.
func (d declarations) hold(ctx context.Context, resource client.Object, finalizer string) error {
	if !controllerutil.AddFinalizer(resource, finalizer) {
		return nil
	}

	if err := d.client.Update(ctx, resource); err != nil {
		return fmt.Errorf("holding %s/%s until what it declares is released: %w", resource.GetNamespace(), resource.GetName(), err)
	}

	return nil
}

// writeStatus applies change to the resource's status, stamped with the generation it describes, and sends nothing
// where that changes nothing, so a recheck that finds the catalog as declared writes no status.
func (d declarations) writeStatus(ctx context.Context, resource declaring, change func(*raskv1alpha1.DeclarationStatus)) error {
	before, ok := resource.DeepCopyObject().(client.Object)
	if !ok {
		return fmt.Errorf("%w: a copy of %s/%s is no API object", errNotAResource, resource.GetNamespace(), resource.GetName())
	}

	change(resource.Declared())
	resource.Declared().ObservedGeneration = resource.GetGeneration()

	if equality.Semantic.DeepEqual(before, resource) {
		return nil
	}

	if err := d.client.Status().Patch(ctx, resource, client.MergeFrom(before)); err != nil {
		return fmt.Errorf("writing the status of %s/%s: %w", resource.GetNamespace(), resource.GetName(), err)
	}

	return nil
}

// errNotAResource is a resource whose deep copy is not an API object, which a generated type never is.
var errNotAResource = errors.New("not an API resource")

// wasReady says whether the last reconcile left the catalog holding this generation as declared, so that a difference
// found now was made behind the declaration rather than one a refusal left.
func wasReady(resource declaring) bool {
	ready := meta.FindStatusCondition(resource.Declared().Conditions, ConditionReady)

	return ready != nil && ready.Status == metav1.ConditionTrue && ready.ObservedGeneration == resource.GetGeneration()
}

// conflict marks the resource as changing nothing, for the reason the message gives.
func conflict(status *raskv1alpha1.DeclarationStatus, generation int64, reason, message string) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionConflict, Status: metav1.ConditionTrue, ObservedGeneration: generation, Reason: reason, Message: message,
	})
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionReady, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: ReasonConflict, Message: message,
	})
}

// noConflict marks the resource as holding its id.
func noConflict(status *raskv1alpha1.DeclarationStatus, generation int64) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionConflict, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: ReasonNone,
		Message: "this resource holds its id",
	})
}

// setDrifted sets the Drifted condition.
func setDrifted(status *raskv1alpha1.DeclarationStatus, generation int64, state metav1.ConditionStatus, reason, message string) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionDrifted, Status: state, ObservedGeneration: generation, Reason: reason, Message: message,
	})
}

// readyCondition is the Ready condition the catalog's answer about object (`project "a"`) amounts to.
func readyCondition(object string, generation int64, answer error) metav1.Condition {
	ready := metav1.Condition{Type: ConditionReady, ObservedGeneration: generation}
	if answer == nil {
		ready.Status = metav1.ConditionTrue
		ready.Reason = ReasonDeclared
		ready.Message = fmt.Sprintf("the catalog holds %s as declared, managed by git", object)

		return ready
	}

	ready.Status = metav1.ConditionFalse
	if problem, ok := errors.AsType[*catalog.ProblemError](answer); ok {
		ready.Reason = ReasonRefused
		ready.Message = problem.Type + ": " + problem.Detail

		return ready
	}

	if errors.Is(answer, catalog.ErrNotFound) {
		ready.Reason = ReasonNotFound
		ready.Message = fmt.Sprintf("the catalog holds no %s that is git's; it is read again", object)

		return ready
	}

	ready.Reason = ReasonCatalogUnreachable
	ready.Message = answer.Error()

	return ready
}

// deletionStarted admits the update that marks a resource for deletion.
func deletionStarted() predicate.Funcs {
	return predicate.Funcs{
		CreateFunc:  func(event.CreateEvent) bool { return false },
		DeleteFunc:  func(event.DeleteEvent) bool { return false },
		GenericFunc: func(event.GenericEvent) bool { return false },
		UpdateFunc: func(e event.UpdateEvent) bool {
			return e.ObjectOld.GetDeletionTimestamp().IsZero() && !e.ObjectNew.GetDeletionTimestamp().IsZero()
		},
	}
}

// gone admits a resource's removal.
func gone() predicate.Funcs {
	return predicate.Funcs{
		CreateFunc:  func(event.CreateEvent) bool { return false },
		DeleteFunc:  func(event.DeleteEvent) bool { return true },
		GenericFunc: func(event.GenericEvent) bool { return false },
		UpdateFunc:  func(event.UpdateEvent) bool { return false },
	}
}

// arrivedOrGone admits a resource's creation and its removal.
func arrivedOrGone() predicate.Funcs {
	return predicate.Funcs{
		CreateFunc:  func(event.CreateEvent) bool { return true },
		DeleteFunc:  func(event.DeleteEvent) bool { return true },
		GenericFunc: func(event.GenericEvent) bool { return false },
		UpdateFunc:  func(event.UpdateEvent) bool { return false },
	}
}

// requestsFor are the reconcile requests of the resources in others other than resource.
func requestsFor(others []client.Object, resource client.Object) []reconcile.Request {
	return requestsOf(slices.DeleteFunc(slices.Clone(others), func(other client.Object) bool {
		return other.GetUID() == resource.GetUID()
	}))
}

// requestsOf are the reconcile requests of listed.
func requestsOf(listed []client.Object) []reconcile.Request {
	requests := make([]reconcile.Request, 0, len(listed))
	for _, o := range listed {
		requests = append(requests, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(o)})
	}

	return requests
}

// namingAProject registers reconciler for kind, a resource that declares an object in the project a project resource
// names: a resource is reconciled when its spec changes or its deletion starts, the others declaring its object (same)
// when one is made or removed, and every resource naming a project resource (naming) when that resource changes, so a
// resource waiting for its project goes on once the project is Ready.
func namingAProject(mgr ctrl.Manager, kind client.Object, name string, same, naming handler.MapFunc, reconciler reconcile.Reconciler) error {
	if err := ctrl.NewControllerManagedBy(mgr).
		For(kind, builder.WithPredicates(predicate.Or[client.Object](predicate.GenerationChangedPredicate{}, deletionStarted()))).
		Watches(kind, handler.EnqueueRequestsFromMapFunc(same), builder.WithPredicates(arrivedOrGone())).
		Watches(&raskv1alpha1.LakehouseProject{}, handler.EnqueueRequestsFromMapFunc(naming), builder.WithPredicates(readinessChanged())).
		Named(name).
		Complete(reconciler); err != nil {
		return fmt.Errorf("registering the %s controller: %w", name, err)
	}

	return nil
}

// objects are pointers to items, as the objects an index lists.
func objects[T any, P interface {
	*T
	client.Object
}](items []T) []client.Object {
	listed := make([]client.Object, 0, len(items))
	for i := range items {
		listed = append(listed, P(&items[i]))
	}

	return listed
}

// readyProject is the Ready project resource ref names in resource's own namespace, or nil, with resource marked
// Waiting, where that resource is missing, not Ready for its generation, or being deleted. Only a resource in the
// declaring resource's namespace is read, so a team attaches what it declares only to a project it declares itself.
func (d declarations) readyProject(ctx context.Context, resource declaring, ref raskv1alpha1.ProjectReference) (*raskv1alpha1.LakehouseProject, error) {
	var project raskv1alpha1.LakehouseProject

	waiting, err := d.readiness(ctx, resource.GetNamespace(), ref.Name, projectReferent, &project)
	if err != nil {
		return nil, err
	}

	if err := d.awaiting(ctx, resource, waiting, ReasonProjectReady, fmt.Sprintf("the project resource %q is Ready", ref.Name)); err != nil {
		return nil, err
	}

	if !waiting.none() {
		return nil, nil
	}

	return &project, nil
}

// readiness reads the resource of kind (project, warehouse, role) named name in namespace into named, and is what a
// resource naming it waits for: none where it stands Ready for its generation and is not being deleted.
func (d declarations) readiness(ctx context.Context, namespace, name string, of referent, named declaring) (wait, error) {
	err := d.client.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, named)
	if err != nil && !apierrors.IsNotFound(err) {
		return wait{}, fmt.Errorf("reading the %s resource %s/%s: %w", of.kind, namespace, name, err)
	}

	switch {
	case apierrors.IsNotFound(err):
		return wait{of.missing, fmt.Sprintf("no %s resource %q stands in namespace %s", of.kind, name, namespace)}, nil
	case !named.GetDeletionTimestamp().IsZero():
		return wait{of.notReady, fmt.Sprintf("the %s resource %q is being deleted", of.kind, name)}, nil
	case !wasReady(named):
		return wait{of.notReady, fmt.Sprintf("the %s resource %q is not Ready", of.kind, name)}, nil
	}

	return wait{}, nil
}

// awaiting writes the Waiting condition: true, with Ready false, for what the resource waits for; otherwise false, for
// the reason and message given.
func (d declarations) awaiting(ctx context.Context, resource declaring, waiting wait, reason, message string) error {
	generation := resource.GetGeneration()

	return d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		state := metav1.ConditionFalse
		if !waiting.none() {
			state, reason, message = metav1.ConditionTrue, waiting.reason, waiting.message

			meta.SetStatusCondition(&status.Conditions, metav1.Condition{
				Type: ConditionReady, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: ReasonWaiting,
				Message: "waiting: " + message,
			})
		}

		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: ConditionWaiting, Status: state, ObservedGeneration: generation, Reason: reason, Message: message,
		})
	})
}

// heldProject is the project id the project resource ref names in namespace declares, where that resource stands and
// holds its id: the project what a resource naming it declares stands in. A project resource is not removed while a
// resource names it, and its id is fixed, so this is the project the object was made in; anything else is errNotHeld.
func (d declarations) heldProject(ctx context.Context, namespace string, ref raskv1alpha1.ProjectReference) (string, error) {
	var project raskv1alpha1.LakehouseProject

	key := client.ObjectKey{Namespace: namespace, Name: ref.Name}
	if err := d.client.Get(ctx, key, &project); err != nil {
		if apierrors.IsNotFound(err) {
			return "", errNotHeld
		}

		return "", fmt.Errorf("reading the project resource %s: %w", key, err)
	}

	var declaring raskv1alpha1.LakehouseProjectList
	if err := d.client.List(ctx, &declaring, client.MatchingFields{idField: project.Spec.ID}); err != nil {
		return "", fmt.Errorf("listing the resources that declare project %q: %w", project.Spec.ID, err)
	}

	if holderOf(&project, objects(declaring.Items), ProjectFinalizer) != nil {
		return "", errNotHeld
	}

	return project.Spec.ID, nil
}

// The fields the reconcilers list resources by.
const (
	// idField indexes a declaring resource by the id it declares.
	idField = ".spec.id"
	// projectRefField indexes a warehouse or role resource by the project resource it names, in its own namespace.
	projectRefField = ".spec.projectRef.name"
	// roleField indexes a role resource by the role it declares: the project resource it names and the role's name,
	// listed in the resource's own namespace.
	roleField = ".spec.role"
	// grantField indexes a grant resource by the grant it declares: its target, rung and grantee, listed in the
	// resource's own namespace.
	grantField = ".spec.grant"
)

// roleKey is the role a role resource declares, as roleField indexes it.
func roleKey(spec raskv1alpha1.LakehouseRoleSpec) string {
	return spec.ProjectRef.Name + "/" + spec.Name
}

// IndexFields registers, once for the manager, the fields every reconciler lists resources by.
func IndexFields(ctx context.Context, mgr ctrl.Manager) error {
	indexer := mgr.GetFieldIndexer()

	if err := indexer.IndexField(ctx, &raskv1alpha1.LakehouseProject{}, idField, func(o client.Object) []string {
		project, ok := o.(*raskv1alpha1.LakehouseProject)
		if !ok {
			return nil
		}

		return []string{project.Spec.ID}
	}); err != nil {
		return fmt.Errorf("indexing projects by id: %w", err)
	}

	if err := indexer.IndexField(ctx, &raskv1alpha1.LakehouseWarehouse{}, idField, func(o client.Object) []string {
		warehouse, ok := o.(*raskv1alpha1.LakehouseWarehouse)
		if !ok {
			return nil
		}

		return []string{warehouse.Spec.ID}
	}); err != nil {
		return fmt.Errorf("indexing warehouses by id: %w", err)
	}

	if err := indexer.IndexField(ctx, &raskv1alpha1.LakehouseWarehouse{}, projectRefField, func(o client.Object) []string {
		warehouse, ok := o.(*raskv1alpha1.LakehouseWarehouse)
		if !ok {
			return nil
		}

		return []string{warehouse.Spec.ProjectRef.Name}
	}); err != nil {
		return fmt.Errorf("indexing warehouses by project resource: %w", err)
	}

	if err := indexer.IndexField(ctx, &raskv1alpha1.LakehouseRole{}, projectRefField, func(o client.Object) []string {
		role, ok := o.(*raskv1alpha1.LakehouseRole)
		if !ok {
			return nil
		}

		return []string{role.Spec.ProjectRef.Name}
	}); err != nil {
		return fmt.Errorf("indexing roles by project resource: %w", err)
	}

	if err := indexer.IndexField(ctx, &raskv1alpha1.LakehouseRole{}, roleField, func(o client.Object) []string {
		role, ok := o.(*raskv1alpha1.LakehouseRole)
		if !ok {
			return nil
		}

		return []string{roleKey(role.Spec)}
	}); err != nil {
		return fmt.Errorf("indexing roles by the role they declare: %w", err)
	}

	if err := indexer.IndexField(ctx, &raskv1alpha1.LakehouseGrant{}, grantField, func(o client.Object) []string {
		grant, ok := o.(*raskv1alpha1.LakehouseGrant)
		if !ok {
			return nil
		}

		return []string{grantKey(grant.Spec)}
	}); err != nil {
		return fmt.Errorf("indexing grants by the grant they declare: %w", err)
	}

	return nil
}

// inItsNamespace succeeds a resource only to another in its own namespace: a resource elsewhere declaring the id is
// another team's, which finds the object released rather than left git's for it.
func inItsNamespace(resource client.Object) func(client.Object) bool {
	return func(other client.Object) bool { return other.GetNamespace() == resource.GetNamespace() }
}
