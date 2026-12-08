// Package controller reconciles the lakehouse's resources with the catalog, through its doors only.
package controller

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog/doors"
)

// The condition types a project's status carries.
const (
	// ConditionReady says whether the catalog holds the object as the resource declares it.
	ConditionReady = "Ready"
	// ConditionConflict says the resource changes nothing, because another resource declares its id or an object of
	// its id stands that git does not declare.
	ConditionConflict = "Conflict"
	// ConditionDrifted says what the last reconcile found changed behind the declaration: set before the correction,
	// cleared once it is made.
	ConditionDrifted = "Drifted"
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
	// ReasonNotFound: the catalog answered, mid-reconcile, that it holds no project of the id that is git's; the next
	// reconcile reads it again and makes, or reports, what stands.
	ReasonNotFound = "NotFound"
	// ReasonConflict: Ready is false because the Conflict condition holds.
	ReasonConflict = "Conflict"
	// ReasonDeclaredElsewhere: an older resource declares the same id.
	ReasonDeclaredElsewhere = "DeclaredElsewhere"
	// ReasonNotDeclaredByGit: a project of the id stands that git does not declare, and the resource does not adopt it.
	ReasonNotDeclaredByGit = "NotDeclaredByGit"
	// ReasonNone: no conflict.
	ReasonNone = "None"
	// ReasonFound: a difference behind the declaration was found and is being corrected.
	ReasonFound = "Found"
	// ReasonCorrected: the difference the message names was corrected.
	ReasonCorrected = "Corrected"
	// ReasonAsDeclared: no reconcile has found a difference behind the declaration.
	ReasonAsDeclared = "AsDeclared"
)

// Finalizer holds a resource until the operator has released or deleted the project it declares.
const Finalizer = "rask.dev/project"

// idField indexes resources by the project id they declare.
const idField = ".spec.id"

// ProjectCatalog is the part of the catalog a project's reconcile calls.
type ProjectCatalog interface {
	ReadProject(ctx context.Context, id string) (*doors.ProjectResponse, error)
	CreateProject(ctx context.Context, id string, adopt bool) error
	SetProtection(ctx context.Context, id string, protected bool) error
	Admins(ctx context.Context, id string) ([]catalog.Admin, error)
	GrantAdmin(ctx context.Context, id, principal string) error
	RevokeAdmin(ctx context.Context, id, user string) error
	ReleaseProject(ctx context.Context, id string) error
	DeleteProject(ctx context.Context, id string) error
}

// LakehouseProjectReconciler makes the catalog hold each declared project as declared, managed by git.
type LakehouseProjectReconciler struct {
	client.Client
	Catalog ProjectCatalog
	// Events records what the operator found and did on a resource, where `kubectl describe` shows it.
	Events events.EventRecorder
	// Recheck is how long after a reconcile the resource is read against the catalog again, so a refusal that a later
	// grant would lift, and a change made behind the declaration, are seen without a change to the resource.
	Recheck time.Duration
}

// +kubebuilder:rbac:groups=rask.dev,resources=lakehouseprojects,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehouseprojects/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehouseprojects/finalizers,verbs=update

// Reconcile makes the catalog hold the resource's project as declared, or, once the resource is deleted, releases or
// deletes the project as its deletion policy says, and writes to the resource's status what the catalog answered.
func (r *LakehouseProjectReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var project raskv1alpha1.LakehouseProject
	if err := r.Get(ctx, req.NamespacedName, &project); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}

	holder, err := r.holder(ctx, &project)
	if err != nil {
		return ctrl.Result{}, err
	}

	if holder != nil {
		return r.yield(ctx, &project, holder)
	}

	if !project.DeletionTimestamp.IsZero() {
		return r.finish(ctx, &project)
	}

	if controllerutil.AddFinalizer(&project, Finalizer) {
		if err := r.Update(ctx, &project); err != nil {
			return ctrl.Result{}, fmt.Errorf("holding %s until its project is released: %w", req.NamespacedName, err)
		}
	}

	return r.converge(ctx, &project)
}

// holder is the resource that holds the project id project declares, where it is another. A resource that already
// holds it, carrying the finalizer, keeps it, so one applied in the same second as the holder never takes over after the
// holder has acted; among the rest the oldest holds it, by creation and then by namespace and name.
func (r *LakehouseProjectReconciler) holder(ctx context.Context, project *raskv1alpha1.LakehouseProject) (*raskv1alpha1.LakehouseProject, error) {
	declaring, err := r.declaring(ctx, project.Spec.ID)
	if err != nil {
		return nil, err
	}

	if len(declaring) == 0 {
		return nil, nil
	}

	first := slices.MinFunc(declaring, func(a, b raskv1alpha1.LakehouseProject) int {
		held := func(p raskv1alpha1.LakehouseProject) int {
			if controllerutil.ContainsFinalizer(&p, Finalizer) {
				return 0
			}

			return 1
		}
		if c := cmp.Compare(held(a), held(b)); c != 0 {
			return c
		}

		if c := a.CreationTimestamp.Compare(b.CreationTimestamp.Time); c != 0 {
			return c
		}

		return cmp.Or(cmp.Compare(a.Namespace, b.Namespace), cmp.Compare(a.Name, b.Name))
	})
	if first.UID == project.UID {
		return nil, nil
	}

	return &first, nil
}

// declaring are the resources the operator watches that declare project id.
func (r *LakehouseProjectReconciler) declaring(ctx context.Context, id string) ([]raskv1alpha1.LakehouseProject, error) {
	var listed raskv1alpha1.LakehouseProjectList
	if err := r.List(ctx, &listed, client.MatchingFields{idField: id}); err != nil {
		return nil, fmt.Errorf("listing the resources that declare project %q: %w", id, err)
	}

	return listed.Items, nil
}

// yield leaves the project to the resource that holds its id: this one reports the conflict and acts on nothing, and
// once deleted it goes without a call to the catalog.
func (r *LakehouseProjectReconciler) yield(ctx context.Context, project, holder *raskv1alpha1.LakehouseProject) (ctrl.Result, error) {
	if !project.DeletionTimestamp.IsZero() {
		return ctrl.Result{}, r.letGo(ctx, project)
	}

	message := fmt.Sprintf("project %q is declared by %s/%s, which holds it; this resource changes nothing",
		project.Spec.ID, holder.Namespace, holder.Name)

	return ctrl.Result{RequeueAfter: r.Recheck}, r.writeStatus(ctx, project, func(status *raskv1alpha1.LakehouseProjectStatus) {
		conflict(status, project.Generation, ReasonDeclaredElsewhere, message)
	})
}

// converge makes the catalog hold the project as declared: made where it is absent, adopted where the resource says
// so, and its admins and protection set to the declaration, with a difference found behind it reported first.
func (r *LakehouseProjectReconciler) converge(ctx context.Context, project *raskv1alpha1.LakehouseProject) (ctrl.Result, error) {
	id := project.Spec.ID

	record, err := r.Catalog.ReadProject(ctx, id)
	made := false

	if errors.Is(err, catalog.ErrNotFound) {
		if err = r.Catalog.CreateProject(ctx, id, project.Spec.Adopt); err == nil {
			made = true
			record, err = r.Catalog.ReadProject(ctx, id)
		}
	}

	if catalog.NotDeclaredByGit(err) {
		message := fmt.Sprintf("project %q stands and git does not declare it; set adopt: true to take it over", id)

		return ctrl.Result{RequeueAfter: r.Recheck}, r.writeStatus(ctx, project, func(status *raskv1alpha1.LakehouseProjectStatus) {
			conflict(status, project.Generation, ReasonNotDeclaredByGit, message)
		})
	}

	var admins []catalog.Admin
	if err == nil {
		admins, err = r.Catalog.Admins(ctx, id)
	}

	if err != nil {
		return r.answered(ctx, project, err)
	}

	differs := differences(project.Spec, record, admins)
	if differs.none() {
		return r.answered(ctx, project, nil)
	}

	drifted := !made && wasReady(project)
	if drifted {
		r.Events.Eventf(project, nil, corev1.EventTypeWarning, ConditionDrifted, "Correct", "the catalog differed from the declaration: %s", differs)

		if err := r.writeStatus(ctx, project, func(status *raskv1alpha1.LakehouseProjectStatus) {
			setDrifted(status, project.Generation, metav1.ConditionTrue, ReasonFound, differs.String())
		}); err != nil {
			return ctrl.Result{}, err
		}
	}

	if err := r.correct(ctx, id, differs); err != nil {
		return r.answered(ctx, project, err)
	}

	return r.answered(ctx, project, nil)
}

// correct makes the catalog hold what differs as declared: a declared admin granted before an undeclared one of git's is
// revoked, so a replaced administrator never leaves the project with none on the way.
func (r *LakehouseProjectReconciler) correct(ctx context.Context, id string, differs difference) error {
	for _, principal := range differs.missing {
		if err := r.Catalog.GrantAdmin(ctx, id, principal); err != nil {
			return err
		}
	}

	for _, user := range differs.undeclared {
		if err := r.Catalog.RevokeAdmin(ctx, id, user); err != nil {
			return err
		}
	}

	if differs.protected != nil {
		return r.Catalog.SetProtection(ctx, id, *differs.protected)
	}

	return nil
}

// answered writes the catalog's answer to the resource's status and says when to read the project again: on the
// controller's backoff when the catalog gave no answer, and on the recheck otherwise. A Drifted condition still set is
// cleared once the catalog holds the project as declared, by whichever reconcile made the correction.
func (r *LakehouseProjectReconciler) answered(ctx context.Context, project *raskv1alpha1.LakehouseProject, answer error) (ctrl.Result, error) {
	ready := readyCondition(project.Spec.ID, project.Generation, answer)

	if err := r.writeStatus(ctx, project, func(status *raskv1alpha1.LakehouseProjectStatus) {
		meta.SetStatusCondition(&status.Conditions, ready)
		noConflict(status, project.Generation)

		switch drifted := meta.FindStatusCondition(status.Conditions, ConditionDrifted); {
		case drifted == nil:
			setDrifted(status, project.Generation, metav1.ConditionFalse, ReasonAsDeclared, "no difference has been found behind the declaration")
		case drifted.Status == metav1.ConditionTrue && answer == nil:
			setDrifted(status, project.Generation, metav1.ConditionFalse, ReasonCorrected, drifted.Message)
		}
	}); err != nil {
		return ctrl.Result{}, err
	}

	if ready.Reason == ReasonCatalogUnreachable {
		// Retried with the controller's backoff: the catalog may be starting, or the network may be down.
		return ctrl.Result{}, answer
	}

	return ctrl.Result{RequeueAfter: r.Recheck}, nil
}

// finish releases or deletes the project of a deleted resource that holds it, as its deletion policy says, and lets
// the resource go once the catalog has: a delete the catalog refuses keeps it, with the refusal on its status, and is
// asked again without force on the recheck. A project another resource still declares stays git's, untouched, for the
// next holder to take.
func (r *LakehouseProjectReconciler) finish(ctx context.Context, project *raskv1alpha1.LakehouseProject) (ctrl.Result, error) {
	if !controllerutil.ContainsFinalizer(project, Finalizer) {
		return ctrl.Result{}, nil
	}

	declaring, err := r.declaring(ctx, project.Spec.ID)
	if err != nil {
		return ctrl.Result{}, err
	}

	if slices.ContainsFunc(declaring, func(other raskv1alpha1.LakehouseProject) bool {
		return other.UID != project.UID && other.DeletionTimestamp.IsZero()
	}) {
		return ctrl.Result{}, r.letGo(ctx, project)
	}

	if err := r.end(ctx, project); err != nil && !errors.Is(err, catalog.ErrNotFound) {
		return r.answered(ctx, project, err)
	}

	return ctrl.Result{}, r.letGo(ctx, project)
}

// end releases or deletes project's project, as its deletion policy says. A delete first clears a protection the
// declaration no longer sets, so a team retires a protected project by unprotecting it in git, as the catalog's refusal
// tells it to.
func (r *LakehouseProjectReconciler) end(ctx context.Context, project *raskv1alpha1.LakehouseProject) error {
	id := project.Spec.ID

	record, err := r.Catalog.ReadProject(ctx, id)
	if err != nil {
		return err
	}

	if project.Spec.DeletionPolicy != raskv1alpha1.DeletionPolicyDelete {
		return r.Catalog.ReleaseProject(ctx, id)
	}

	if record.Protected != nil && *record.Protected && !project.Spec.Protected {
		if err := r.Catalog.SetProtection(ctx, id, false); err != nil {
			return err
		}
	}

	return r.Catalog.DeleteProject(ctx, id)
}

// letGo drops the operator's finalizer, so the resource's deletion completes.
func (r *LakehouseProjectReconciler) letGo(ctx context.Context, project *raskv1alpha1.LakehouseProject) error {
	if !controllerutil.RemoveFinalizer(project, Finalizer) {
		return nil
	}

	if err := client.IgnoreNotFound(r.Update(ctx, project)); err != nil {
		return fmt.Errorf("letting %s/%s go: %w", project.Namespace, project.Name, err)
	}

	return nil
}

// writeStatus applies change to the resource's status, stamped with the generation it describes.
func (r *LakehouseProjectReconciler) writeStatus(ctx context.Context, project *raskv1alpha1.LakehouseProject,
	change func(*raskv1alpha1.LakehouseProjectStatus),
) error {
	before := project.DeepCopy()

	change(&project.Status)
	project.Status.ObservedGeneration = project.Generation

	if err := r.Status().Patch(ctx, project, client.MergeFrom(before)); err != nil {
		return fmt.Errorf("writing the status of %s/%s: %w", project.Namespace, project.Name, err)
	}

	return nil
}

// wasReady says whether the last reconcile left the catalog holding this generation as declared, so that a difference
// found now was made behind the declaration rather than one a refusal left.
func wasReady(project *raskv1alpha1.LakehouseProject) bool {
	ready := meta.FindStatusCondition(project.Status.Conditions, ConditionReady)

	return ready != nil && ready.Status == metav1.ConditionTrue && ready.ObservedGeneration == project.Generation
}

// conflict marks the resource as changing nothing, for the reason the message gives.
func conflict(status *raskv1alpha1.LakehouseProjectStatus, generation int64, reason, message string) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionConflict, Status: metav1.ConditionTrue, ObservedGeneration: generation, Reason: reason, Message: message,
	})
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionReady, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: ReasonConflict, Message: message,
	})
}

// noConflict marks the resource as holding its id.
func noConflict(status *raskv1alpha1.LakehouseProjectStatus, generation int64) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionConflict, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: ReasonNone,
		Message: "this resource holds its project id",
	})
}

// setDrifted sets the Drifted condition.
func setDrifted(status *raskv1alpha1.LakehouseProjectStatus, generation int64, state metav1.ConditionStatus, reason, message string) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionDrifted, Status: state, ObservedGeneration: generation, Reason: reason, Message: message,
	})
}

// readyCondition is the Ready condition the catalog's answer amounts to.
func readyCondition(id string, generation int64, answer error) metav1.Condition {
	ready := metav1.Condition{Type: ConditionReady, ObservedGeneration: generation}
	if answer == nil {
		ready.Status = metav1.ConditionTrue
		ready.Reason = ReasonDeclared
		ready.Message = fmt.Sprintf("the catalog holds project %q as declared, managed by git", id)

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
		ready.Message = fmt.Sprintf("the catalog holds no project %q that is git's; it is read again", id)

		return ready
	}

	ready.Reason = ReasonCatalogUnreachable
	ready.Message = answer.Error()

	return ready
}

// difference is what the catalog holds otherwise than the resource declares.
type difference struct {
	// missing are declared admins the catalog does not hold, by principal.
	missing []string
	// undeclared are admins git granted that the resource no longer declares, as the catalog names them.
	undeclared []string
	// protected is the declared protection, where the catalog holds the other.
	protected *bool
}

// differences compares the catalog's record and admins of a project with its declaration. An admin granted at a door
// is no difference: the declaration names only what git grants.
func differences(spec raskv1alpha1.LakehouseProjectSpec, record *doors.ProjectResponse, admins []catalog.Admin) difference {
	var differs difference

	held := make(map[string]bool, len(admins))
	for _, admin := range admins {
		held[admin.User] = true
	}

	declared := make(map[string]bool, len(spec.Admins))
	for _, principal := range spec.Admins {
		declared[userOf(principal)] = true

		if !held[userOf(principal)] {
			differs.missing = append(differs.missing, principal)
		}
	}

	for _, admin := range admins {
		if admin.Git && !declared[admin.User] {
			differs.undeclared = append(differs.undeclared, admin.User)
		}
	}

	if protected := record.Protected != nil && *record.Protected; protected != spec.Protected {
		differs.protected = &spec.Protected
	}

	return differs
}

// userOf is the subject the catalog stores for a principal.
func userOf(principal string) string {
	return "user:" + principal
}

func (d difference) none() bool {
	return len(d.missing) == 0 && len(d.undeclared) == 0 && d.protected == nil
}

func (d difference) String() string {
	var parts []string
	if len(d.missing) > 0 {
		parts = append(parts, "admins missing: "+strings.Join(d.missing, ", "))
	}

	if len(d.undeclared) > 0 {
		parts = append(parts, "admins git no longer declares: "+strings.Join(d.undeclared, ", "))
	}

	if d.protected != nil {
		parts = append(parts, fmt.Sprintf("protected: %t declared", *d.protected))
	}

	return strings.Join(parts, "; ")
}

// SetupWithManager registers the reconciler for LakehouseProject: a resource is reconciled when its spec changes or its
// deletion starts, and the others declaring its id when one is made or removed, so the next holder takes over.
func (r *LakehouseProjectReconciler) SetupWithManager(ctx context.Context, mgr ctrl.Manager) error {
	if err := mgr.GetFieldIndexer().IndexField(ctx, &raskv1alpha1.LakehouseProject{}, idField, func(o client.Object) []string {
		project, ok := o.(*raskv1alpha1.LakehouseProject)
		if !ok {
			return nil
		}

		return []string{project.Spec.ID}
	}); err != nil {
		return fmt.Errorf("indexing projects by id: %w", err)
	}

	if err := ctrl.NewControllerManagedBy(mgr).
		For(&raskv1alpha1.LakehouseProject{}, builder.WithPredicates(predicate.Or[client.Object](predicate.GenerationChangedPredicate{}, deletionStarted()))).
		Watches(&raskv1alpha1.LakehouseProject{}, handler.EnqueueRequestsFromMapFunc(r.sameID),
			builder.WithPredicates(arrivedOrGone())).
		Named("lakehouseproject").
		Complete(r); err != nil {
		return fmt.Errorf("registering the project controller: %w", err)
	}

	return nil
}

// sameID are the other resources that declare the project o declares.
func (r *LakehouseProjectReconciler) sameID(ctx context.Context, o client.Object) []reconcile.Request {
	project, ok := o.(*raskv1alpha1.LakehouseProject)
	if !ok {
		return nil
	}

	declaring, err := r.declaring(ctx, project.Spec.ID)
	if err != nil {
		// A map function has no error to return: the others are reconciled again on their recheck.
		logf.FromContext(ctx).Error(err, "the resources declaring a project could not be listed", "project", project.Spec.ID)

		return nil
	}

	requests := make([]reconcile.Request, 0, len(declaring))
	for _, other := range declaring {
		if other.UID != project.UID {
			requests = append(requests, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(&other)})
		}
	}

	return requests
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

// arrivedOrGone admits a resource's creation and its removal.
func arrivedOrGone() predicate.Funcs {
	return predicate.Funcs{
		CreateFunc:  func(event.CreateEvent) bool { return true },
		DeleteFunc:  func(event.DeleteEvent) bool { return true },
		GenericFunc: func(event.GenericEvent) bool { return false },
		UpdateFunc:  func(event.UpdateEvent) bool { return false },
	}
}
