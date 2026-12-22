package controller

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"math/rand/v2"
	"net/http"
	"slices"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/events"
	"k8s.io/client-go/util/workqueue"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	raskv1alpha1 "rask.dev/operator/api/v1alpha1"
	"rask.dev/operator/internal/catalog"
)

// The condition types a declaring resource's status carries.
const (
	// ConditionReady says whether the catalog holds the object as the resource declares it.
	ConditionReady = "Ready"
	// ConditionConflict says the resource changes nothing, because another resource declares its id or an object of
	// its id stands that git does not declare.
	ConditionConflict = "Conflict"
	// ConditionDrifted says what a reconcile found the catalog holding otherwise than declared: set before the
	// correction, cleared once it is made.
	ConditionDrifted = "Drifted"
	// ConditionWaiting says the resource changes nothing yet, because something it names is missing or not Ready.
	ConditionWaiting = "Waiting"
	// ConditionCatalogAnswered says whether the catalog answered when the operator last asked it about the resource. The
	// other conditions keep what it answered before.
	ConditionCatalogAnswered = "CatalogAnswered"
)

// The reasons the conditions carry.
const (
	// ReasonDeclared: the catalog holds the object as declared.
	ReasonDeclared = "Declared"
	// ReasonRefused: a door refused the change; the message is the catalog's problem type and detail.
	ReasonRefused = "Refused"
	// ReasonCatalogUnreachable: the catalog gave no answer about the request (catalog.ErrUnavailable among others).
	ReasonCatalogUnreachable = "CatalogUnreachable"
	// ReasonAnswered: the catalog answered, whatever it answered.
	ReasonAnswered = "Answered"
	// ReasonNotFound: the object disappeared, or stopped being git's, during the reconcile; the next one reads it again.
	ReasonNotFound = "NotFound"
	// ReasonConflict: Ready is false because the Conflict condition holds.
	ReasonConflict = "Conflict"
	// ReasonDeclaredElsewhere: an older resource declares the same id.
	ReasonDeclaredElsewhere = "DeclaredElsewhere"
	// ReasonNotDeclaredByGit: an object of the id stands that git does not declare, and the resource does not adopt it.
	ReasonNotDeclaredByGit = "NotDeclaredByGit"
	// ReasonNotAllowed: the resource's namespace may not declare the id (Scope).
	ReasonNotAllowed = "NotAllowed"
	// ReasonOperatorRoleMissing: the operator has lost its catalog role, so an absence it was answered proves nothing and
	// the deleted resource is kept.
	ReasonOperatorRoleMissing = "OperatorRoleMissing"
	// ReasonNone: no conflict.
	ReasonNone = "None"
	// ReasonFound: a difference was found and is being corrected.
	ReasonFound = "Found"
	// ReasonCorrected: the difference the message names was corrected.
	ReasonCorrected = "Corrected"
	// ReasonAsDeclared: no reconcile has found a difference.
	ReasonAsDeclared = "AsDeclared"
	// ReasonWaiting: Ready is false because the Waiting condition holds.
	ReasonWaiting = "Waiting"
	// ReasonProjectMissing: the project resource named does not stand in the resource's namespace.
	ReasonProjectMissing = "ProjectMissing"
	// ReasonProjectNotReady: the project resource named is not Ready, is being deleted, or declares an id its namespace
	// may not declare.
	ReasonProjectNotReady = "ProjectNotReady"
	// ReasonProjectReady: the project resource named is Ready.
	ReasonProjectReady = "ProjectReady"
	// ReasonDependentsRemain: a deleted resource waits for the resources that name it to be deleted first.
	ReasonDependentsRemain = "DependentsRemain"
	// ReasonWarehouseMissing: the warehouse resource named does not stand in the resource's namespace.
	ReasonWarehouseMissing = "WarehouseMissing"
	// ReasonWarehouseNotReady: the warehouse resource named is not Ready, is being deleted, or declares an id its
	// namespace may not declare.
	ReasonWarehouseNotReady = "WarehouseNotReady"
	// ReasonRoleMissing: the role resource named does not stand in the resource's namespace.
	ReasonRoleMissing = "RoleMissing"
	// ReasonRoleNotReady: the role resource named is not Ready, or is being deleted.
	ReasonRoleNotReady = "RoleNotReady"
	// ReasonNamespaceMissing: the catalog holds no namespace of the path the grant names.
	ReasonNamespaceMissing = "NamespaceMissing"
	// ReasonResolved: everything the grant names stands.
	ReasonResolved = "Resolved"
)

// referent is a kind of resource another names, and the reasons for waiting while it is missing or not Ready.
type referent struct {
	kind, missing, notReady string
}

var (
	projectReferent   = referent{"project", ReasonProjectMissing, ReasonProjectNotReady}
	warehouseReferent = referent{"warehouse", ReasonWarehouseMissing, ReasonWarehouseNotReady}
	roleReferent      = referent{"role", ReasonRoleMissing, ReasonRoleNotReady}
)

// wait is why a resource changes nothing yet; the zero value waits for nothing.
type wait struct {
	reason, message string
}

func (w wait) none() bool { return w.reason == "" }

// declaring is a resource that declares one object in the catalog, and the status the operator writes on it.
type declaring interface {
	client.Object
	Declared() *raskv1alpha1.DeclarationStatus
}

// declarations is what every reconciler of a declaring resource shares.
type declarations struct {
	client  client.Client
	events  events.EventRecorder
	recheck time.Duration
	scope   Scope
}

// next is the recheck, spread by up to a fifth, so resources reconciled together at start are not always read together.
func (d declarations) next() time.Duration {
	return d.recheck + rand.N(d.recheck/5+1) //nolint:gosec // G404: a spread of timers, which nobody gains by predicting
}

// inScope keeps resource and those of others whose namespace may declare the id, so a resource outside its list cannot
// hold the id against one inside.
func inScope(resource client.Object, others []client.Object, allowed func(namespace string) bool) []client.Object {
	return slices.DeleteFunc(others, func(other client.Object) bool {
		return other.GetUID() != resource.GetUID() && !allowed(other.GetNamespace())
	})
}

// outside handles a resource whose namespace may not declare its object: it reports Conflict and calls no door. One
// that held the object before its namespace's list was narrowed releases it once deleted, whatever its deletion policy,
// unless a resource inside the list declares it.
func (d declarations) outside(ctx context.Context, resource declaring, others []client.Object, e ending) (ctrl.Result, error) {
	if !resource.GetDeletionTimestamp().IsZero() {
		e.deleting = false

		return d.finish(ctx, resource, others, func(client.Object) bool { return true }, e)
	}

	message := outOfScope(resource.GetNamespace(), e.object)

	return ctrl.Result{RequeueAfter: d.next()}, d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		conflict(status, resource.GetGeneration(), ReasonNotAllowed, message)
	})
}

// holderOf is the resource among others that holds the id resource declares, or nil where resource does. One carrying
// finalizer already holds it; creation times have one-second resolution, so without that a resource applied in the same
// second could take over after the holder has acted. Among the rest the oldest holds it, then the first by namespace
// and name.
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

// yield leaves the object to holder: resource reports the conflict, and once deleted goes without a call to the catalog.
func (d declarations) yield(ctx context.Context, resource declaring, holder client.Object, object, finalizer string) (ctrl.Result, error) {
	if !resource.GetDeletionTimestamp().IsZero() {
		return ctrl.Result{}, d.letGo(ctx, resource, finalizer)
	}

	message := fmt.Sprintf("%s is declared by %s/%s, which holds it; this resource changes nothing", object, holder.GetNamespace(), holder.GetName())

	return ctrl.Result{RequeueAfter: d.next()}, d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		conflict(status, resource.GetGeneration(), ReasonDeclaredElsewhere, message)
	})
}

// notAdopted reports an object that stands and git does not declare, which the resource does not adopt.
func (d declarations) notAdopted(ctx context.Context, resource declaring, object string) (ctrl.Result, error) {
	message := object + " stands and git does not declare it; set adopt: true to take it over"

	return ctrl.Result{RequeueAfter: d.next()}, d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		conflict(status, resource.GetGeneration(), ReasonNotDeclaredByGit, message)
		setAnswered(status, resource.GetGeneration())
	})
}

// drifted records a difference before it is corrected, as a Warning event and the Drifted condition.
func (d declarations) drifted(ctx context.Context, resource declaring, differs string) error {
	d.events.Eventf(resource, nil, corev1.EventTypeWarning, ConditionDrifted, "Correct", "the catalog differed from the declaration: %s", differs)

	return d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		setDrifted(status, resource.GetGeneration(), metav1.ConditionTrue, ReasonFound, differs)
	})
}

// answered writes the catalog's answer about object to the resource's status and says when to read it again: on the
// controller's backoff when the catalog gave no answer, and on the recheck otherwise. No answer leaves a true Ready
// condition as it stands, since the resources naming this one would otherwise stop on one dropped connection, and is
// said by CatalogAnswered.
//
// also changes the status in the same write.
func (d declarations) answered(ctx context.Context, resource declaring, object string, answer error, also ...func()) (ctrl.Result, error) {
	generation := resource.GetGeneration()
	ready := readyCondition(object, generation, answer)

	unanswered := ready.Reason == ReasonCatalogUnreachable
	if unanswered && wasReady(resource) {
		return ctrl.Result{}, errors.Join(answer, d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
			setUnanswered(status, generation, ready.Message)
		}))
	}

	if err := d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		meta.SetStatusCondition(&status.Conditions, ready)
		noConflict(status, generation)

		if unanswered {
			setUnanswered(status, generation, ready.Message)
		} else {
			setAnswered(status, generation)
		}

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

	if unanswered {
		return ctrl.Result{}, answer
	}

	return ctrl.Result{RequeueAfter: d.next()}, nil
}

// ending is how a deleted resource's object is released or deleted, as its deletion policy says.
type ending struct {
	// object names it in a status message (`warehouse "a"`), and finalizer is the one the resource holds it by.
	object, finalizer string
	// deleting says the policy is Delete; otherwise it is Retain.
	deleting bool
	// protected is the declared protection. A Delete first clears a protection the declaration does not set, so a team
	// retires a protected object by unprotecting it in git.
	protected bool
	// held reads the object and answers whether it is protected, ErrNotFound where none of its id is git's,
	// errNotHeld where the one that stands is not the object the resource declares, or errCannotExist where the
	// catalog refuses the id itself.
	held func(context.Context) (bool, error)
	// authorized is catalog.Client.Authorized for the object's project.
	authorized func(context.Context) error
	// release hands the object back to its doors; unprotect clears its protection; remove deletes it without force.
	release, unprotect, remove func(context.Context) error
}

// On errNotHeld, errNothingToEnd and errCannotExist a deleted resource is let go with the catalog left as it stands.
var errNotHeld = errors.New("the object of this id is not the one the resource declares")

var errNothingToEnd = errors.New("the resource made nothing to end")

var errCannotExist = errors.New("the catalog refuses the id: no object of it can stand")

// cannotExist is errCannotExist where a read door answered 400, which it does for an id no object can have, and err
// otherwise.
func cannotExist(err error) error {
	if problem, ok := errors.AsType[*catalog.ProblemError](err); ok && problem.Status == http.StatusBadRequest {
		return fmt.Errorf("%w: %w", errCannotExist, err)
	}

	return err
}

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

// finish ends the object of a deleted resource that holds it, and then lets the resource go. An end the catalog refuses
// keeps the resource, with the refusal on its status, until a recheck succeeds. An object another resource declares
// (not being deleted, and one succeeds admits) is left git's for that resource. An absence the catalog answers counts
// only once the operator has proved it still holds its role, since a door answers an identity without it the same.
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
	case errors.Is(err, errNothingToEnd):
	case errors.Is(err, errCannotExist):
		d.events.Eventf(resource, nil, corev1.EventTypeNormal, "LeftAsItStands", "Release",
			"the catalog refuses the id of %s, so nothing of it stands to end", e.object)
	case errors.Is(err, catalog.ErrNotFound):
		if proof := e.authorized(ctx); proof != nil {
			return d.unproven(ctx, resource, e.object, proof)
		}
	case err != nil:
		return d.answered(ctx, resource, e.object, err)
	}

	return ctrl.Result{}, d.letGo(ctx, resource, e.finalizer)
}

// dependentsRemain says whether resources that name a deleted resource remain (others and the grants), and writes them
// to its status.
func (d declarations) dependentsRemain(ctx context.Context, resource declaring, others ...string) (bool, error) {
	grants, err := d.grantsNaming(ctx, resource)
	if err != nil {
		return false, err
	}

	names := slices.Clone(others)
	for _, grant := range grants {
		names = append(names, "grant "+grant.GetName())
	}

	if len(names) == 0 {
		return false, nil
	}

	message := "waits for the resources that name it to be deleted first: " + strings.Join(names, ", ")

	return true, d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: ConditionReady, Status: metav1.ConditionFalse, ObservedGeneration: resource.GetGeneration(),
			Reason: ReasonDependentsRemain, Message: message,
		})
	})
}

// unproven keeps a deleted resource whose object the catalog answered absent while the operator could not prove its
// role: the object may still stand, locked as git's, and letting the resource go would leave nothing to release it.
func (d declarations) unproven(ctx context.Context, resource declaring, object string, proof error) (ctrl.Result, error) {
	if !errors.Is(proof, catalog.ErrNotPermitted) {
		return d.answered(ctx, resource, object, proof)
	}

	message := fmt.Sprintf("the catalog answered %s absent, and no longer takes the operator as the declaring identity "+
		"(the estate role operator is missing from its account); the resource is kept until the role is restored", object)

	return ctrl.Result{RequeueAfter: d.next()}, d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: ConditionReady, Status: metav1.ConditionFalse, ObservedGeneration: resource.GetGeneration(),
			Reason: ReasonOperatorRoleMissing, Message: message,
		})
		setAnswered(status, resource.GetGeneration())
	})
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

// hold adds the operator's finalizer, so the resource outlives the object it declares.
func (d declarations) hold(ctx context.Context, resource client.Object, finalizer string) error {
	if !controllerutil.AddFinalizer(resource, finalizer) {
		return nil
	}

	if err := d.client.Update(ctx, resource); err != nil {
		return fmt.Errorf("holding %s/%s until what it declares is released: %w", resource.GetNamespace(), resource.GetName(), err)
	}

	return nil
}

// writeStatus applies change to the resource's status, stamped with its generation, and sends nothing where the status
// is unchanged.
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

var errNotAResource = errors.New("not an API resource")

// wasReady says whether the last reconcile left the catalog holding this generation as declared. A difference found
// after that was made in the catalog, and is drift.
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

func setDrifted(status *raskv1alpha1.DeclarationStatus, generation int64, state metav1.ConditionStatus, reason, message string) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionDrifted, Status: state, ObservedGeneration: generation, Reason: reason, Message: message,
	})
}

func setAnswered(status *raskv1alpha1.DeclarationStatus, generation int64) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionCatalogAnswered, Status: metav1.ConditionTrue, ObservedGeneration: generation, Reason: ReasonAnswered,
		Message: "the catalog answered when it was last asked",
	})
}

func setUnanswered(status *raskv1alpha1.DeclarationStatus, generation int64, message string) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionCatalogAnswered, Status: metav1.ConditionFalse, ObservedGeneration: generation,
		Reason: ReasonCatalogUnreachable, Message: message,
	})
}

// readyCondition is the Ready condition for the catalog's answer about object (`project "a"`).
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

func requestsOf(listed []client.Object) []reconcile.Request {
	requests := make([]reconcile.Request, 0, len(listed))
	for _, o := range listed {
		requests = append(requests, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(o)})
	}

	return requests
}

// namingAProject builds the controller of kind, whose resources name a project resource. same maps a resource to the
// others declaring its object, and naming maps a project resource to the resources that name it.
func namingAProject(mgr ctrl.Manager, kind client.Object, same, naming handler.MapFunc) *builder.Builder {
	return ctrl.NewControllerManagedBy(mgr).
		For(kind, builder.WithPredicates(predicate.Or[client.Object](predicate.GenerationChangedPredicate{}, deletionStarted()))).
		Watches(kind, handler.EnqueueRequestsFromMapFunc(same), builder.WithPredicates(arrivedOrGone())).
		Watches(&raskv1alpha1.LakehouseProject{}, handler.EnqueueRequestsFromMapFunc(naming), builder.WithPredicates(readinessChanged()))
}

// firstRetry is the wait before a failed reconcile is tried again, which doubles with each failure in a row.
const firstRetry = 5 * time.Millisecond

// retrying bounds the wait between two failed reconciles by recheck, so an outage that ends is noticed as soon as any
// other change of the catalog is. The library's own bound is 1000 s.
func retrying(recheck time.Duration) controller.Options {
	return controller.Options{
		RateLimiter: workqueue.NewTypedItemExponentialFailureRateLimiter[reconcile.Request](firstRetry, recheck),
	}
}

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
// Waiting, where there is none. No other namespace is read, so a team attaches objects only to its own projects.
func (d declarations) readyProject(ctx context.Context, resource declaring, ref raskv1alpha1.ProjectReference) (*raskv1alpha1.LakehouseProject, error) {
	var project raskv1alpha1.LakehouseProject

	waiting, err := d.readiness(ctx, resource.GetNamespace(), ref.Name, projectReferent, &project)
	if err != nil {
		return nil, err
	}

	if !waiting.none() {
		return nil, d.awaiting(ctx, resource, waiting)
	}

	if err := d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		setWaiting(status, resource.GetGeneration(), ReasonProjectReady, fmt.Sprintf("the project resource %q is Ready", ref.Name))
	}); err != nil {
		return nil, err
	}

	return &project, nil
}

// readiness reads the resource name of namespace into named, and is what a resource naming it waits for: none where it
// is Ready for its generation and not being deleted.
func (d declarations) readiness(ctx context.Context, namespace, name string, of referent, named declaring) (wait, error) {
	waiting, err := d.standing(ctx, namespace, name, of, named)

	switch {
	case err != nil || !waiting.none():
		return waiting, err
	case !named.GetDeletionTimestamp().IsZero():
		return wait{of.notReady, fmt.Sprintf("the %s resource %q is being deleted", of.kind, name)}, nil
	case !wasReady(named):
		return wait{of.notReady, fmt.Sprintf("the %s resource %q is not Ready", of.kind, name)}, nil
	}

	return wait{}, nil
}

// standing is readiness for a resource that may be being deleted or not Ready: none where it exists, holds its id and
// its namespace may declare it. A resource that yields its id to another, or was never answered for, does not hold it,
// and a grant found through it could be the holder's.
func (d declarations) standing(ctx context.Context, namespace, name string, of referent, named declaring) (wait, error) {
	err := d.client.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, named)
	if err != nil && !apierrors.IsNotFound(err) {
		return wait{}, fmt.Errorf("reading the %s resource %s/%s: %w", of.kind, namespace, name, err)
	}

	switch {
	case apierrors.IsNotFound(err):
		return wait{of.missing, fmt.Sprintf("no %s resource %q stands in namespace %s", of.kind, name, namespace)}, nil
	case !meta.IsStatusConditionFalse(named.Declared().Conditions, ConditionConflict):
		return wait{of.notReady, fmt.Sprintf("the %s resource %q is not Ready", of.kind, name)}, nil
	case !d.allowed(named):
		return wait{of.notReady, fmt.Sprintf("the %s resource %q declares an id namespace %s may not declare", of.kind, name, namespace)}, nil
	}

	return wait{}, nil
}

// allowed says whether named's namespace may declare what it declares. A Ready condition may predate a narrowed list, so
// it is no substitute. A role is confined through its project resource, which its own readiness checks.
func (d declarations) allowed(named declaring) bool {
	switch resource := named.(type) {
	case *raskv1alpha1.LakehouseProject:
		return d.scope.project(resource.Namespace, resource.Spec.ID)
	case *raskv1alpha1.LakehouseWarehouse:
		return d.scope.warehouse(resource.Namespace, resource.Spec.ID)
	default:
		return true
	}
}

// awaiting marks the resource Waiting and not Ready for what waiting names. also changes the status in the same write.
func (d declarations) awaiting(ctx context.Context, resource declaring, waiting wait, also ...func()) error {
	generation := resource.GetGeneration()

	return d.writeStatus(ctx, resource, func(status *raskv1alpha1.DeclarationStatus) {
		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: ConditionReady, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: ReasonWaiting,
			Message: "waiting: " + waiting.message,
		})
		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: ConditionWaiting, Status: metav1.ConditionTrue, ObservedGeneration: generation, Reason: waiting.reason,
			Message: waiting.message,
		})

		for _, change := range also {
			change()
		}
	})
}

// setWaiting marks the resource as waiting for nothing.
func setWaiting(status *raskv1alpha1.DeclarationStatus, generation int64, reason, message string) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionWaiting, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: reason, Message: message,
	})
}

// heldProject is the id of the project the project resource ref of namespace declares, or errNotHeld where that resource
// is missing or does not hold its id. A project resource outlives the resources naming it and its id is fixed, so this
// is the project their objects were made in.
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
	// projectRefField indexes a warehouse or role resource by the project resource it names.
	projectRefField = ".spec.projectRef.name"
	// roleField indexes a role resource by roleKey, unique in the resource's namespace only.
	roleField = ".spec.role"
	// grantField indexes a grant resource by grantKey, unique in the resource's namespace only.
	grantField = ".spec.grant"
)

func roleKey(spec raskv1alpha1.LakehouseRoleSpec) string {
	return spec.ProjectRef.Name + "/" + spec.Name
}

// IndexFields registers the fields the reconcilers list resources by. Call it once per manager.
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

// inItsNamespace admits as a successor only a resource in resource's own namespace: one elsewhere is another team's, and
// finds the object released.
func inItsNamespace(resource client.Object) func(client.Object) bool {
	return func(other client.Object) bool { return other.GetNamespace() == resource.GetNamespace() }
}
