// Package controller reconciles the lakehouse's resources with the catalog, through its doors only.
package controller

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog/doors"
)

// ProjectFinalizer holds a resource until the operator has released or deleted the project it declares.
const ProjectFinalizer = "rask.dev/project"

// ProjectCatalog is the part of the catalog a project's reconcile calls.
type ProjectCatalog interface {
	ReadProject(ctx context.Context, id string) (*doors.ProjectResponse, error)
	CreateProject(ctx context.Context, id string, adopt bool) error
	SetProtection(ctx context.Context, id string, protected bool) error
	Members(ctx context.Context, id string, rung doors.Rung) ([]catalog.Member, error)
	GrantMember(ctx context.Context, id, principal string, rung doors.Rung) error
	RevokeMember(ctx context.Context, id, user string, rung doors.Rung) error
	ReleaseProject(ctx context.Context, id string) error
	Authorized(ctx context.Context, project string) error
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
	// Scope is what each watched namespace may declare.
	Scope Scope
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

	id := project.Spec.ID

	others, err := r.declaring(ctx, id)
	if err != nil {
		return ctrl.Result{}, err
	}

	// Checked before any door is called and before the finalizer is added: the operator acts for every namespace it
	// watches, so a namespace is admitted only to the ids its list names.
	allowed := r.Scope.project(project.Namespace, id)
	others = inScope(&project, others, func(namespace string) bool { return r.Scope.project(namespace, id) })

	if holder := holderOf(&project, others, ProjectFinalizer); allowed && holder != nil {
		return r.declarations().yield(ctx, &project, holder, projectObject(id), ProjectFinalizer)
	}

	if !project.DeletionTimestamp.IsZero() {
		if waiting, err := r.dependentsRemain(ctx, &project); err != nil || waiting {
			return ctrl.Result{RequeueAfter: r.declarations().next()}, err
		}

		if !allowed {
			return r.declarations().outside(ctx, &project, others, r.ending(&project))
		}

		return r.declarations().finish(ctx, &project, others, inItsNamespace(&project), r.ending(&project))
	}

	if !allowed {
		return r.declarations().outside(ctx, &project, others, r.ending(&project))
	}

	if err := r.declarations().hold(ctx, &project, ProjectFinalizer); err != nil {
		return ctrl.Result{}, err
	}

	return r.converge(ctx, &project)
}

// declarations is the reconciler's share of what every declaring resource's reconcile does.
func (r *LakehouseProjectReconciler) declarations() declarations {
	return declarations{client: r.Client, events: r.Events, recheck: r.Recheck, scope: r.Scope}
}

// dependentsRemain says whether a deleted resource still waits for the warehouse and role resources of its namespace
// that name it, and says so on its status: they are ended first, so each of them can still read the project its own
// deletion judges by.
func (r *LakehouseProjectReconciler) dependentsRemain(ctx context.Context, project *raskv1alpha1.LakehouseProject) (bool, error) {
	naming := []client.ListOption{client.InNamespace(project.Namespace), client.MatchingFields{projectRefField: project.Name}}

	var warehouses raskv1alpha1.LakehouseWarehouseList
	if err := r.List(ctx, &warehouses, naming...); err != nil {
		return false, fmt.Errorf("listing the warehouse resources that name %s/%s: %w", project.Namespace, project.Name, err)
	}

	var roles raskv1alpha1.LakehouseRoleList
	if err := r.List(ctx, &roles, naming...); err != nil {
		return false, fmt.Errorf("listing the role resources that name %s/%s: %w", project.Namespace, project.Name, err)
	}

	names := make([]string, 0, len(warehouses.Items)+len(roles.Items))
	for i := range warehouses.Items {
		names = append(names, "warehouse "+warehouses.Items[i].Name)
	}

	for i := range roles.Items {
		names = append(names, "role "+roles.Items[i].Name)
	}

	if len(names) == 0 {
		return false, nil
	}

	message := "waits for the resources that name it to be deleted first: " + strings.Join(names, ", ")

	return true, r.declarations().writeStatus(ctx, project, func(status *raskv1alpha1.DeclarationStatus) {
		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: ConditionReady, Status: metav1.ConditionFalse, ObservedGeneration: project.Generation,
			Reason: ReasonDependentsRemain, Message: message,
		})
	})
}

// projectObject names project id in a status message.
func projectObject(id string) string {
	return fmt.Sprintf("project %q", id)
}

// declaring are the resources the operator watches that declare project id.
func (r *LakehouseProjectReconciler) declaring(ctx context.Context, id string) ([]client.Object, error) {
	var listed raskv1alpha1.LakehouseProjectList
	if err := r.List(ctx, &listed, client.MatchingFields{idField: id}); err != nil {
		return nil, fmt.Errorf("listing the resources that declare project %q: %w", id, err)
	}

	return objects(listed.Items), nil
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
		return r.declarations().notAdopted(ctx, project, projectObject(id))
	}

	var admins []catalog.Member
	if err == nil {
		admins, err = r.Catalog.Members(ctx, id, catalog.AdminRung)
	}

	if err != nil {
		return r.declarations().answered(ctx, project, projectObject(id), err)
	}

	differs := differences(project.Spec, record, admins)
	if differs.none() {
		return r.declarations().answered(ctx, project, projectObject(id), nil)
	}

	if !made && wasReady(project) {
		if err := r.declarations().drifted(ctx, project, differs.String()); err != nil {
			return ctrl.Result{}, err
		}
	}

	return r.declarations().answered(ctx, project, projectObject(id), r.correct(ctx, id, differs))
}

// correct makes the catalog hold what differs as declared: a declared admin granted before an undeclared one of git's is
// revoked, so a replaced administrator never leaves the project with none on the way.
func (r *LakehouseProjectReconciler) correct(ctx context.Context, id string, differs difference) error {
	for _, principal := range differs.missing {
		if err := r.Catalog.GrantMember(ctx, id, principal, catalog.AdminRung); err != nil {
			return err
		}
	}

	for _, user := range differs.undeclared {
		if err := r.Catalog.RevokeMember(ctx, id, user, catalog.AdminRung); err != nil {
			return err
		}
	}

	if differs.protected != nil {
		return r.Catalog.SetProtection(ctx, id, *differs.protected)
	}

	return nil
}

// ending ends project's project, as its deletion policy says.
func (r *LakehouseProjectReconciler) ending(project *raskv1alpha1.LakehouseProject) ending {
	id := project.Spec.ID

	return ending{
		object:    projectObject(id),
		finalizer: ProjectFinalizer,
		deleting:  project.Spec.DeletionPolicy == raskv1alpha1.DeletionPolicyDelete,
		protected: project.Spec.Protected,
		held: func(ctx context.Context) (bool, error) {
			record, err := r.Catalog.ReadProject(ctx, id)
			if err != nil {
				return false, cannotExist(err)
			}

			return record.Protected != nil && *record.Protected, nil
		},
		authorized: func(ctx context.Context) error { return r.Catalog.Authorized(ctx, id) },
		release:    func(ctx context.Context) error { return r.Catalog.ReleaseProject(ctx, id) },
		unprotect:  func(ctx context.Context) error { return r.Catalog.SetProtection(ctx, id, false) },
		remove:     func(ctx context.Context) error { return r.Catalog.DeleteProject(ctx, id) },
	}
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
func differences(spec raskv1alpha1.LakehouseProjectSpec, record *doors.ProjectResponse, admins []catalog.Member) difference {
	var differs difference

	held := make(map[string]bool, len(admins))
	for _, admin := range admins {
		held[admin.User] = true
	}

	declared := make(map[string]bool, len(spec.Admins))
	for _, principal := range spec.Admins {
		declared[catalog.UserOf(principal)] = true

		if !held[catalog.UserOf(principal)] {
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
// deletion starts, the others declaring its id when one is made or removed, so the next holder takes over, and the one
// a warehouse or role resource names when that resource is removed, so a deletion that waited for it goes on.
func (r *LakehouseProjectReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if err := ctrl.NewControllerManagedBy(mgr).
		For(&raskv1alpha1.LakehouseProject{}, builder.WithPredicates(predicate.Or[client.Object](predicate.GenerationChangedPredicate{}, deletionStarted()))).
		Watches(&raskv1alpha1.LakehouseProject{}, handler.EnqueueRequestsFromMapFunc(r.sameID),
			builder.WithPredicates(arrivedOrGone())).
		Watches(&raskv1alpha1.LakehouseWarehouse{}, handler.EnqueueRequestsFromMapFunc(projectNamed),
			builder.WithPredicates(gone())).
		Watches(&raskv1alpha1.LakehouseRole{}, handler.EnqueueRequestsFromMapFunc(projectNamed),
			builder.WithPredicates(gone())).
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

	others, err := r.declaring(ctx, project.Spec.ID)
	if err != nil {
		// A map function has no error to return: the others are reconciled again on their recheck.
		logf.FromContext(ctx).Error(err, "the resources declaring a project could not be listed", "project", project.Spec.ID)

		return nil
	}

	return requestsFor(others, project)
}

// projectNamed is the project resource the warehouse or role resource o names, in its namespace.
func projectNamed(_ context.Context, o client.Object) []reconcile.Request {
	var ref raskv1alpha1.ProjectReference

	switch named := o.(type) {
	case *raskv1alpha1.LakehouseWarehouse:
		ref = named.Spec.ProjectRef
	case *raskv1alpha1.LakehouseRole:
		ref = named.Spec.ProjectRef
	default:
		return nil
	}

	return []reconcile.Request{{NamespacedName: client.ObjectKey{Namespace: o.GetNamespace(), Name: ref.Name}}}
}
