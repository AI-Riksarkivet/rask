package controller

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"k8s.io/client-go/tools/events"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog/doors"
)

// RoleFinalizer holds a resource until the operator has released or deleted the role it declares.
const RoleFinalizer = "rask.dev/role"

// RoleCatalog is the part of the catalog a role's reconcile calls.
type RoleCatalog interface {
	DeclareRole(ctx context.Context, wanted catalog.Role) (catalog.DeclaredRole, error)
	ReadRole(ctx context.Context, project string, id openapi_types.UUID) (*doors.Role, error)
	AssignRole(ctx context.Context, project string, id openapi_types.UUID, principal string) error
	UnassignRole(ctx context.Context, project string, id openapi_types.UUID, assignee string) error
	ReleaseRole(ctx context.Context, project string, id openapi_types.UUID) error
	DeleteRole(ctx context.Context, project string, id openapi_types.UUID) error
	Authorized(ctx context.Context, project string) error
}

// LakehouseRoleReconciler makes the catalog hold each declared role as declared, managed by git, with exactly its
// declared members, in the project its own namespace's project resource declares.
type LakehouseRoleReconciler struct {
	client.Client
	Catalog RoleCatalog
	// Events records what the operator found and did on a resource, where `kubectl describe` shows it.
	Events events.EventRecorder
	// Recheck is how long after a reconcile the resource is read against the catalog again.
	Recheck time.Duration
	// Scope is what each watched namespace may declare.
	Scope Scope
}

// +kubebuilder:rbac:groups=rask.dev,resources=lakehouseroles,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehouseroles/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehouseroles/finalizers,verbs=update

// Reconcile makes the catalog hold the resource's role as declared once its project's resource is Ready, or, once the
// resource is deleted, releases or deletes the role as its deletion policy says, and writes to the resource's status
// what the catalog answered.
func (r *LakehouseRoleReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var role raskv1alpha1.LakehouseRole
	if err := r.Get(ctx, req.NamespacedName, &role); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}

	others, err := r.declaring(ctx, role.Namespace, role.Spec)
	if err != nil {
		return ctrl.Result{}, err
	}

	object := roleObject(role.Spec)
	if holder := holderOf(&role, others, RoleFinalizer); holder != nil {
		return r.declarations().yield(ctx, &role, holder, object, RoleFinalizer)
	}

	if !role.DeletionTimestamp.IsZero() {
		return r.declarations().finish(ctx, &role, others, inItsNamespace(&role), r.ending(&role))
	}

	project, err := r.declarations().readyProject(ctx, &role, role.Spec.ProjectRef)
	if err != nil {
		return ctrl.Result{}, err
	}

	if project == nil {
		return ctrl.Result{RequeueAfter: r.declarations().next()}, nil
	}

	if err := r.declarations().hold(ctx, &role, RoleFinalizer); err != nil {
		return ctrl.Result{}, err
	}

	return r.converge(ctx, &role, project.Spec.ID)
}

// declarations is the reconciler's share of what every declaring resource's reconcile does.
func (r *LakehouseRoleReconciler) declarations() declarations {
	return declarations{client: r.Client, events: r.Events, recheck: r.Recheck, scope: r.Scope}
}

// roleObject names the role a resource declares in a status message.
func roleObject(spec raskv1alpha1.LakehouseRoleSpec) string {
	return fmt.Sprintf("role %q of project resource %q", spec.Name, spec.ProjectRef.Name)
}

// declaring are the resources in namespace that declare the role spec declares: of the same project resource, under the
// same name. A resource elsewhere names another namespace's project resource, so it declares another role, or one of a
// project only its own namespace's resource may hold.
func (r *LakehouseRoleReconciler) declaring(ctx context.Context, namespace string, spec raskv1alpha1.LakehouseRoleSpec) ([]client.Object, error) {
	var listed raskv1alpha1.LakehouseRoleList
	if err := r.List(ctx, &listed, client.InNamespace(namespace), client.MatchingFields{roleField: roleKey(spec)}); err != nil {
		return nil, fmt.Errorf("listing the resources that declare %s: %w", roleObject(spec), err)
	}

	return objects(listed.Items), nil
}

// wantedRole is the declared create of a role resource's spec in project.
func wantedRole(spec raskv1alpha1.LakehouseRoleSpec, project string, adopt bool) catalog.Role {
	return catalog.Role{Project: project, Name: spec.Name, Description: spec.Description, Adopt: adopt}
}

// converge makes the catalog hold the role as declared, in project: made where it is absent, adopted where the resource
// says so, its description set by the declared create, and exactly its declared members in it, with a difference found
// behind the declaration reported first. A role ended behind the declaration is made again, and reported so.
func (r *LakehouseRoleReconciler) converge(ctx context.Context, role *raskv1alpha1.LakehouseRole, project string) (ctrl.Result, error) {
	object := roleObject(role.Spec)

	declared, err := r.declared(ctx, role, project)
	// An adopting create is refused this way only for a reason its problem names (a role in it git does not declare),
	// which the Ready condition carries.
	if catalog.NotDeclaredByGit(err) && !role.Spec.Adopt {
		return r.declarations().notAdopted(ctx, role, object)
	}

	if err != nil {
		return r.declarations().answered(ctx, role, object, err)
	}

	id := declared.Role.Id
	observed := func() { role.Status.ID = id.String() }

	differs := memberDifferences(role.Spec.Members, declared.Assignees())
	differs.ended = declared.Made && wasReady(role)

	if differs.none() {
		return r.declarations().answered(ctx, role, object, nil, observed)
	}

	if wasReady(role) {
		if err := r.declarations().drifted(ctx, role, differs.String()); err != nil {
			return ctrl.Result{}, err
		}
	}

	return r.declarations().answered(ctx, role, object, r.correct(ctx, project, id, differs), observed)
}

// declared is the role as the catalog holds it. A resource Ready for its generation reads it at the read door by the
// id its status reports, which answers the role as it stands and writes nothing; the declared create answers it
// otherwise, and where the read finds it gone or other than declared, making it where it is absent and setting its
// description. The create is a write the catalog audits, so it is not sent on every recheck.
func (r *LakehouseRoleReconciler) declared(ctx context.Context, role *raskv1alpha1.LakehouseRole, project string) (catalog.DeclaredRole, error) {
	if id, err := uuid.Parse(role.Status.ID); err == nil && wasReady(role) {
		record, err := r.Catalog.ReadRole(ctx, project, id)
		if err != nil && !errors.Is(err, catalog.ErrNotFound) {
			return catalog.DeclaredRole{}, err
		}

		if err == nil && asDeclared(record, role.Spec, project) {
			return catalog.DeclaredRole{Role: record}, nil
		}
	}

	return r.Catalog.DeclareRole(ctx, wantedRole(role.Spec, project, role.Spec.Adopt))
}

// asDeclared says whether the catalog holds record as git's role of the declared name and description, in project.
func asDeclared(record *doors.Role, spec raskv1alpha1.LakehouseRoleSpec, project string) bool {
	return record.Project == project && record.Name == spec.Name &&
		record.ManagedBy != nil && *record.ManagedBy == doors.RoleManagedByGit &&
		ptr.Equal(record.Description, spec.Description)
}

// correct puts every declared member missing from the role in it before it takes out anyone it holds that the
// declaration does not name, so a member replaced in git never leaves the role, or a project it administers, empty on
// the way.
func (r *LakehouseRoleReconciler) correct(ctx context.Context, project string, id openapi_types.UUID, differs memberDifference) error {
	for _, principal := range differs.missing {
		if err := r.Catalog.AssignRole(ctx, project, id, principal); err != nil {
			return err
		}
	}

	for _, assignee := range differs.undeclared {
		if err := r.Catalog.UnassignRole(ctx, project, id, assignee); err != nil {
			return err
		}
	}

	return nil
}

// ending ends role's role, as its deletion policy says, and only where the catalog holds it as git's, of the declared
// name, in the project its namespace's project resource declares and holds. The role is found by the id the resource's
// status reports and judged by the catalog's answer, so a role that ended behind the declaration is left ended rather
// than made again. A resource whose status reports no id (its create's answer was never written) finds its role by the
// declared create, which never adopts: one that had not stood is made by that create, and deleted again whatever the
// policy, since there was nothing to keep.
func (r *LakehouseRoleReconciler) ending(role *raskv1alpha1.LakehouseRole) ending {
	var (
		project string
		id      openapi_types.UUID
		made    bool
	)

	return ending{
		object:    roleObject(role.Spec),
		finalizer: RoleFinalizer,
		deleting:  role.Spec.DeletionPolicy == raskv1alpha1.DeletionPolicyDelete,
		held: func(ctx context.Context) (bool, error) {
			held, err := r.declarations().heldProject(ctx, role.Namespace, role.Spec.ProjectRef)
			if err != nil {
				return false, err
			}

			project = held
			id, made, err = r.endedRole(ctx, role, held)

			return false, err
		},
		authorized: func(ctx context.Context) error { return r.Catalog.Authorized(ctx, project) },
		release: func(ctx context.Context) error {
			if made {
				return r.Catalog.DeleteRole(ctx, project, id)
			}

			return r.Catalog.ReleaseRole(ctx, project, id)
		},
		// A role carries no deletion protection, so held never reports one to clear.
		unprotect: func(context.Context) error { return nil },
		remove:    func(ctx context.Context) error { return r.Catalog.DeleteRole(ctx, project, id) },
	}
}

// endedRole is the id of the role a deleted resource ends in project, and whether finding it made it: errNotHeld where
// the role that stands is not the one the resource declares, and ErrNotFound where none stands that is git's.
func (r *LakehouseRoleReconciler) endedRole(ctx context.Context, role *raskv1alpha1.LakehouseRole, project string) (openapi_types.UUID, bool, error) {
	if role.Status.ID == "" {
		declared, err := r.Catalog.DeclareRole(ctx, wantedRole(role.Spec, project, false))
		if catalog.NotDeclaredByGit(err) {
			return openapi_types.UUID{}, false, errNotHeld
		}

		if err != nil {
			return openapi_types.UUID{}, false, err
		}

		return declared.Role.Id, declared.Made, nil
	}

	id, err := uuid.Parse(role.Status.ID)
	if err != nil {
		return openapi_types.UUID{}, false, fmt.Errorf("%w: the status reports role id %q", errNotHeld, role.Status.ID)
	}

	record, err := r.Catalog.ReadRole(ctx, project, id)
	if err != nil {
		return openapi_types.UUID{}, false, err
	}

	if record.Project != project || record.Name != role.Spec.Name {
		return openapi_types.UUID{}, false, errNotHeld
	}

	return id, false, nil
}

// memberDifference is who the catalog holds in a role otherwise than the resource declares.
type memberDifference struct {
	// missing are declared members the role does not hold, by principal.
	missing []string
	// undeclared are assignees the role holds that the resource does not declare, as the catalog names them.
	undeclared []string
	// ended says the role had ended behind the declaration, and the declared create made it again.
	ended bool
}

// memberDifferences compares a role's direct assignees with its declared members. Every assignee counts, a role in it
// included: the declaration names exactly who is in the role.
func memberDifferences(members, assignees []string) memberDifference {
	var differs memberDifference

	declared := make(map[string]bool, len(members))
	for _, principal := range members {
		declared[catalog.UserOf(principal)] = true

		if !slices.Contains(assignees, catalog.UserOf(principal)) {
			differs.missing = append(differs.missing, principal)
		}
	}

	for _, assignee := range assignees {
		if !declared[assignee] {
			differs.undeclared = append(differs.undeclared, assignee)
		}
	}

	return differs
}

func (d memberDifference) none() bool {
	return len(d.missing) == 0 && len(d.undeclared) == 0 && !d.ended
}

func (d memberDifference) String() string {
	var parts []string
	if d.ended {
		parts = append(parts, "the role had ended and was made again")
	}

	if len(d.missing) > 0 {
		parts = append(parts, "members missing: "+strings.Join(d.missing, ", "))
	}

	if len(d.undeclared) > 0 {
		parts = append(parts, "members git does not declare: "+strings.Join(d.undeclared, ", "))
	}

	return strings.Join(parts, "; ")
}

// SetupWithManager registers the reconciler for LakehouseRole: a resource is reconciled when its spec changes or its
// deletion starts, the others declaring its role when one is made or removed, and every role naming a project resource
// when that resource changes, so a role waiting for its project goes on once the project is Ready.
func (r *LakehouseRoleReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return namingAProject(mgr, &raskv1alpha1.LakehouseRole{}, "lakehouserole", r.sameRole, r.ofProject, r)
}

// sameRole are the other resources that declare the role o declares.
func (r *LakehouseRoleReconciler) sameRole(ctx context.Context, o client.Object) []reconcile.Request {
	role, ok := o.(*raskv1alpha1.LakehouseRole)
	if !ok {
		return nil
	}

	others, err := r.declaring(ctx, role.Namespace, role.Spec)
	if err != nil {
		// A map function has no error to return: the others are reconciled again on their recheck.
		logf.FromContext(ctx).Error(err, "the resources declaring a role could not be listed", "role", roleObject(role.Spec))

		return nil
	}

	return requestsFor(others, role)
}

// ofProject are the role resources that name the project resource o, in its namespace.
func (r *LakehouseRoleReconciler) ofProject(ctx context.Context, o client.Object) []reconcile.Request {
	var listed raskv1alpha1.LakehouseRoleList
	if err := r.List(ctx, &listed, client.InNamespace(o.GetNamespace()), client.MatchingFields{projectRefField: o.GetName()}); err != nil {
		// A map function has no error to return: the roles are reconciled again on their recheck.
		logf.FromContext(ctx).Error(err, "the roles naming a project resource could not be listed", "project", o.GetName())

		return nil
	}

	return requestsOf(objects(listed.Items))
}
