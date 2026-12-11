package controller

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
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

// GrantFinalizer holds a resource until the operator has revoked the grant it made.
const GrantFinalizer = "rask.dev/grant"

// GrantCatalog is the part of the catalog a grant's reconcile calls: the access doors and the declared grants they
// recorded, and the project's members door, which alone grants a project's member rung.
type GrantCatalog interface {
	DeclaredGrants(ctx context.Context, kind, id string) ([]doors.DeclaredGrant, error)
	GrantAccess(ctx context.Context, a catalog.Access) (catalog.Outcome, error)
	RevokeAccess(ctx context.Context, a catalog.Access) (catalog.Outcome, error)
	Members(ctx context.Context, id string, rung doors.Rung) ([]catalog.Member, error)
	GrantMember(ctx context.Context, id, principal string, rung doors.Rung) error
	RevokeMember(ctx context.Context, id, user string, rung doors.Rung) error
	Authorized(ctx context.Context, project string) error
}

// LakehouseGrantReconciler makes the catalog hold each declared grant, made as git's, on the project, warehouse or
// namespace its resource names, and revokes it once the resource is deleted.
type LakehouseGrantReconciler struct {
	client.Client
	Catalog GrantCatalog
	// Events records what the operator found and did on a resource, where `kubectl describe` shows it.
	Events events.EventRecorder
	// Recheck is how long after a reconcile the resource is read against the catalog again.
	Recheck time.Duration
	// Scope is what each watched namespace may declare.
	Scope Scope
}

// +kubebuilder:rbac:groups=rask.dev,resources=lakehousegrants,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehousegrants/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=rask.dev,resources=lakehousegrants/finalizers,verbs=update

// Reconcile makes the catalog hold the resource's grant once what it names is Ready, or, once the resource is deleted,
// revokes the grant it made, and writes to the resource's status what the catalog answered.
func (r *LakehouseGrantReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var grant raskv1alpha1.LakehouseGrant
	if err := r.Get(ctx, req.NamespacedName, &grant); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}

	others, err := r.declaring(ctx, grant.Namespace, grant.Spec)
	if err != nil {
		return ctrl.Result{}, err
	}

	object := grantObject(grant.Spec)
	if holder := holderOf(&grant, others, GrantFinalizer); holder != nil {
		return r.declarations().yield(ctx, &grant, holder, object, GrantFinalizer)
	}

	if !grant.DeletionTimestamp.IsZero() {
		return r.declarations().finish(ctx, &grant, others, inItsNamespace(&grant), r.ending(&grant))
	}

	resolved, waiting, err := r.resolve(ctx, &grant)
	if err != nil {
		return ctrl.Result{}, err
	}

	if !waiting.none() {
		return ctrl.Result{RequeueAfter: r.declarations().next()}, r.declarations().awaiting(ctx, &grant, waiting, "", "")
	}

	if err := r.declarations().hold(ctx, &grant, GrantFinalizer); err != nil {
		return ctrl.Result{}, err
	}

	return r.converge(ctx, &grant, resolved.access)
}

// declarations is the reconciler's share of what every declaring resource's reconcile does.
func (r *LakehouseGrantReconciler) declarations() declarations {
	return declarations{client: r.Client, events: r.Events, recheck: r.Recheck, scope: r.Scope}
}

// grantObject names the grant a resource declares in a status message.
func grantObject(spec raskv1alpha1.LakehouseGrantSpec) string {
	return fmt.Sprintf("the grant of %s to %s on %s", spec.Relation, grantee(spec), grantTarget(spec.Target, "."))
}

// grantee names the principal or role resource a grant is made to.
func grantee(spec raskv1alpha1.LakehouseGrantSpec) string {
	if spec.RoleRef != nil {
		return "the members of role resource " + spec.RoleRef.Name
	}

	return spec.Principal
}

// grantTarget names the resource, and the path beneath it, a grant is made on; a namespace's path is joined by sep.
func grantTarget(target raskv1alpha1.GrantTarget, sep string) string {
	switch {
	case target.ProjectRef != nil:
		return "project resource " + target.ProjectRef.Name
	case target.WarehouseRef != nil:
		return "warehouse resource " + target.WarehouseRef.Name
	default:
		return fmt.Sprintf("namespace %s of warehouse resource %s", strings.Join(target.Namespace.Path, sep), target.Namespace.WarehouseRef.Name)
	}
}

// grantKey is the grant a resource declares, as grantField indexes it: its target, rung and grantee, which are fixed. A
// path is joined by $, which no segment holds, as the catalog joins it, so ["a.b"] and ["a", "b"] are two namespaces.
func grantKey(spec raskv1alpha1.LakehouseGrantSpec) string {
	return grantTarget(spec.Target, "$") + "|" + spec.Relation + "|" + grantee(spec)
}

// declaring are the resources in namespace that declare the grant spec declares.
func (r *LakehouseGrantReconciler) declaring(ctx context.Context, namespace string, spec raskv1alpha1.LakehouseGrantSpec) ([]client.Object, error) {
	var listed raskv1alpha1.LakehouseGrantList
	if err := r.List(ctx, &listed, client.InNamespace(namespace), client.MatchingFields{grantField: grantKey(spec)}); err != nil {
		return nil, fmt.Errorf("listing the resources that declare %s: %w", grantObject(spec), err)
	}

	return objects(listed.Items), nil
}

// resolvedGrant is a grant at the catalog's doors, and the project its object stands in.
type resolvedGrant struct {
	access  catalog.Access
	project string
}

// resolve is the grant a resource declares at the catalog's doors, read from the resources it names in its own
// namespace, or what it waits for where one of them is missing, not Ready, or declares an id the namespace may not.
func (r *LakehouseGrantReconciler) resolve(ctx context.Context, grant *raskv1alpha1.LakehouseGrant) (resolvedGrant, wait, error) {
	d := r.declarations()
	resolved := resolvedGrant{access: catalog.Access{Relation: grant.Spec.Relation, User: grant.Spec.Principal}}
	access := &resolved.access

	switch target := grant.Spec.Target; {
	case target.ProjectRef != nil:
		var project raskv1alpha1.LakehouseProject
		if waiting, err := d.readiness(ctx, grant.Namespace, target.ProjectRef.Name, projectReferent, &project); err != nil || !waiting.none() {
			return resolved, waiting, err
		}

		access.Kind, access.ID = catalog.KindProject, project.Spec.ID
		resolved.project = project.Spec.ID
	default:
		var warehouse raskv1alpha1.LakehouseWarehouse
		if waiting, err := d.readiness(ctx, grant.Namespace, warehouseNamed(target), warehouseReferent, &warehouse); err != nil || !waiting.none() {
			return resolved, waiting, err
		}

		var project raskv1alpha1.LakehouseProject
		if waiting, err := d.readiness(ctx, grant.Namespace, warehouse.Spec.ProjectRef.Name, projectReferent, &project); err != nil || !waiting.none() {
			return resolved, waiting, err
		}

		access.Kind, access.ID = catalog.KindWarehouse, warehouse.Spec.ID
		if target.Namespace != nil {
			access.Kind, access.ID = catalog.KindNamespace, strings.Join(append([]string{warehouse.Spec.ID}, target.Namespace.Path...), "$")
		}

		resolved.project = project.Spec.ID
	}

	if grant.Spec.RoleRef == nil {
		return resolved, wait{}, nil
	}

	var role raskv1alpha1.LakehouseRole
	if waiting, err := d.readiness(ctx, grant.Namespace, grant.Spec.RoleRef.Name, roleReferent, &role); err != nil || !waiting.none() {
		return resolved, waiting, err
	}

	access.User = "role:" + role.Status.ID + "#assignee"

	return resolved, wait{}, nil
}

// warehouseNamed is the warehouse resource a grant on a warehouse, or on a namespace of one, names.
func warehouseNamed(target raskv1alpha1.GrantTarget) string {
	if target.WarehouseRef != nil {
		return target.WarehouseRef.Name
	}

	return target.Namespace.WarehouseRef.Name
}

// throughMembers says whether the grant is a project's member rung, which only the project's members door grants.
func throughMembers(a catalog.Access) bool {
	return a.Kind == catalog.KindProject && a.Relation == string(doors.RungMember)
}

// converge makes the catalog hold the grant as git's. A grant the catalog no longer held after the resource was Ready
// was revoked behind the declaration: it is reported, and made again.
func (r *LakehouseGrantReconciler) converge(ctx context.Context, grant *raskv1alpha1.LakehouseGrant, access catalog.Access) (ctrl.Result, error) {
	object := grantObject(grant.Spec)

	outcome, err := r.grant(ctx, access, grant.Status.Granted)
	if errors.Is(err, catalog.ErrNotFound) && access.Kind == catalog.KindNamespace {
		waiting := wait{ReasonNamespaceMissing, fmt.Sprintf("the catalog holds no namespace %q; the grant is made once it does", access.ID)}

		return ctrl.Result{RequeueAfter: r.declarations().next()}, r.declarations().awaiting(ctx, grant, waiting, "", "")
	}

	resolved := func() {
		setWaiting(grant.Declared(), grant.Generation, ReasonResolved, "everything the grant names stands")
	}

	if err != nil {
		return r.declarations().answered(ctx, grant, object, err, resolved)
	}

	if outcome.Changed && wasReady(grant) {
		if err := r.declarations().drifted(ctx, grant, "the grant had been revoked and was made again"); err != nil {
			return ctrl.Result{}, err
		}
	}

	return r.declarations().answered(ctx, grant, object, nil, resolved, func() {
		grant.Status.Granted = &raskv1alpha1.GrantedObject{Kind: access.Kind, ID: access.ID, User: outcome.User, Object: outcome.Object}
	})
}

// grant makes the catalog hold the grant, through the members door for a project's member rung and the access door of
// the target's kind otherwise, and answers whether it changed what the catalog holds. Each door is read before it is
// asked, so a recheck of a grant the catalog holds makes no write it audits.
func (r *LakehouseGrantReconciler) grant(ctx context.Context, access catalog.Access, reported *raskv1alpha1.GrantedObject) (catalog.Outcome, error) {
	if throughMembers(access) {
		return r.grantMember(ctx, access)
	}

	return r.grantAccess(ctx, access, reported)
}

// grantAccess asks the access door of the target's kind for the grant, unless the status already reports it and the
// object's declared grants hold it. The object the status reports comes only from the door's answer, since a
// namespace's is its uuid, which the declared grants do not name; so a grant the status does not yet report is asked
// for, and the door answers it unchanged where the catalog holds it.
func (r *LakehouseGrantReconciler) grantAccess(ctx context.Context, access catalog.Access, reported *raskv1alpha1.GrantedObject) (catalog.Outcome, error) {
	user := subjectOf(access.User)
	if reported == nil || reported.Kind != access.Kind || reported.ID != access.ID || reported.User != user {
		return r.Catalog.GrantAccess(ctx, access)
	}

	declared, err := r.Catalog.DeclaredGrants(ctx, access.Kind, access.ID)
	if err != nil {
		return catalog.Outcome{}, err
	}

	// The door names a principal by its key and a role's members as written; subjectOf spells both as the status does.
	held := slices.ContainsFunc(declared, func(d doors.DeclaredGrant) bool {
		return d.Held && d.Relation == access.Relation && subjectOf(d.Grantee) == user
	})
	if held {
		return catalog.Outcome{Object: reported.Object, User: reported.User}, nil
	}

	return r.Catalog.GrantAccess(ctx, access)
}

// grantMember grants a project's member rung through its members door, where the door does not list it already.
func (r *LakehouseGrantReconciler) grantMember(ctx context.Context, access catalog.Access) (catalog.Outcome, error) {
	outcome := catalog.Outcome{Object: catalog.KindProject + ":" + access.ID, User: subjectOf(access.User)}

	members, err := r.Catalog.Members(ctx, access.ID, doors.RungMember)
	if err != nil {
		return catalog.Outcome{}, err
	}

	if slices.ContainsFunc(members, func(m catalog.Member) bool { return m.User == outcome.User }) {
		return outcome, nil
	}

	outcome.Changed = true

	return outcome, r.Catalog.GrantMember(ctx, access.ID, access.User, doors.RungMember)
}

// subjectOf is the subject the catalog stores a grant to user under: a role's members as named, a principal under
// its user id.
func subjectOf(user string) string {
	if strings.HasPrefix(user, "role:") {
		return user
	}

	return catalog.UserOf(user)
}

// ending revokes the grant the resource made, as revoked finds it. The catalog revokes only a grant git made: the same
// rung granted at a door before the resource existed stays.
func (r *LakehouseGrantReconciler) ending(grant *raskv1alpha1.LakehouseGrant) ending {
	var made resolvedGrant

	revoke := func(ctx context.Context) error {
		access := made.access

		var err error
		if throughMembers(access) {
			err = r.Catalog.RevokeMember(ctx, access.ID, access.User, doors.RungMember)
		} else {
			_, err = r.Catalog.RevokeAccess(ctx, access)
		}

		// A grant whose status names nothing granted was made at most by a request that ended before its status was
		// written. The catalog judges a revoke as it judges the grant, so a revoke it refuses for a reason of the
		// request names a grant it would have refused: nothing of the resource's stands. A refusal of the operator
		// itself says nothing of the grant, and keeps the resource.
		if problem, refused := errors.AsType[*catalog.ProblemError](err); refused && problem.Status != http.StatusForbidden &&
			grant.Status.Granted == nil {
			return errNothingToEnd
		}

		return err
	}

	return ending{
		object:    grantObject(grant.Spec),
		finalizer: GrantFinalizer,
		deleting:  true,
		held: func(ctx context.Context) (bool, error) {
			resolved, err := r.revoked(ctx, grant)
			made = resolved

			return false, err
		},
		authorized: func(ctx context.Context) error { return r.Catalog.Authorized(ctx, made.project) },
		release:    revoke,
		// A grant carries no deletion protection, so held never reports one to clear.
		unprotect: func(context.Context) error { return nil },
		remove:    revoke,
	}
}

// revoked is the grant a deleted resource revokes, and the project its object stands in. Where everything the resource
// names still resolves, the grant is read from it again, and the one its status reports must be that grant; otherwise
// the status's grant is taken only where its object is a project or warehouse a resource in the grant's own namespace
// declares, so a status written by anything but the operator revokes nothing the namespace does not declare. A resource
// whose status reports no grant and whose referents no longer resolve made none.
func (r *LakehouseGrantReconciler) revoked(ctx context.Context, grant *raskv1alpha1.LakehouseGrant) (resolvedGrant, error) {
	resolved, waiting, err := r.resolve(ctx, grant)
	if err != nil {
		return resolvedGrant{}, err
	}

	status := grant.Status.Granted

	switch {
	case waiting.none() && status == nil:
		return resolved, nil
	case waiting.none():
		if status.Kind != resolved.access.Kind || status.ID != resolved.access.ID || status.User != subjectOf(resolved.access.User) {
			return resolvedGrant{}, errNotHeld
		}

		resolved.access.User = status.User

		return resolved, nil
	case status == nil:
		return resolvedGrant{}, errNothingToEnd
	}

	project, err := r.declaredHere(ctx, grant.Namespace, status)
	if err != nil {
		return resolvedGrant{}, err
	}

	return resolvedGrant{
		access:  catalog.Access{Kind: status.Kind, ID: status.ID, User: status.User, Relation: grant.Spec.Relation},
		project: project,
	}, nil
}

// declaredHere is the project the object of granted stands in, where a project or warehouse resource of namespace,
// within what the namespace may declare, declares that object (a namespace's warehouse being its id's first segment),
// and errNotHeld otherwise. A warehouse resource stands only while the project resource it names does, so that names
// the project.
func (r *LakehouseGrantReconciler) declaredHere(ctx context.Context, namespace string, granted *raskv1alpha1.GrantedObject) (string, error) {
	if granted.Kind == catalog.KindProject {
		var projects raskv1alpha1.LakehouseProjectList
		if err := r.List(ctx, &projects, client.InNamespace(namespace), client.MatchingFields{idField: granted.ID}); err != nil {
			return "", fmt.Errorf("listing the project resources of %s that declare %q: %w", namespace, granted.ID, err)
		}

		if len(projects.Items) == 0 || !r.Scope.project(namespace, granted.ID) {
			return "", errNotHeld
		}

		return granted.ID, nil
	}

	id, _, _ := strings.Cut(granted.ID, "$")

	var warehouses raskv1alpha1.LakehouseWarehouseList
	if err := r.List(ctx, &warehouses, client.InNamespace(namespace), client.MatchingFields{idField: id}); err != nil {
		return "", fmt.Errorf("listing the warehouse resources of %s that declare %q: %w", namespace, id, err)
	}

	if len(warehouses.Items) == 0 || !r.Scope.warehouse(namespace, id) {
		return "", errNotHeld
	}

	var project raskv1alpha1.LakehouseProject

	key := client.ObjectKey{Namespace: namespace, Name: warehouses.Items[0].Spec.ProjectRef.Name}
	if err := r.Get(ctx, key, &project); err != nil {
		if apierrors.IsNotFound(err) {
			return "", errNotHeld
		}

		return "", fmt.Errorf("reading the project resource %s: %w", key, err)
	}

	return project.Spec.ID, nil
}

// setWaiting marks the resource as waiting for nothing, for the reason given.
func setWaiting(status *raskv1alpha1.DeclarationStatus, generation int64, reason, message string) {
	meta.SetStatusCondition(&status.Conditions, metav1.Condition{
		Type: ConditionWaiting, Status: metav1.ConditionFalse, ObservedGeneration: generation, Reason: reason, Message: message,
	})
}

// SetupWithManager registers the reconciler for LakehouseGrant: a resource is reconciled when it is made or its
// deletion starts, the others declaring its grant when one is made or removed, and every grant naming a project,
// warehouse or role resource when that resource's readiness changes, so a waiting grant goes on once it is Ready.
func (r *LakehouseGrantReconciler) SetupWithManager(mgr ctrl.Manager) error {
	naming := handler.EnqueueRequestsFromMapFunc(r.naming)

	if err := ctrl.NewControllerManagedBy(mgr).
		For(&raskv1alpha1.LakehouseGrant{}, builder.WithPredicates(predicate.Or[client.Object](predicate.GenerationChangedPredicate{}, deletionStarted()))).
		Watches(&raskv1alpha1.LakehouseGrant{}, handler.EnqueueRequestsFromMapFunc(r.sameGrant), builder.WithPredicates(arrivedOrGone())).
		Watches(&raskv1alpha1.LakehouseProject{}, naming, builder.WithPredicates(readinessChanged())).
		Watches(&raskv1alpha1.LakehouseWarehouse{}, naming, builder.WithPredicates(readinessChanged())).
		Watches(&raskv1alpha1.LakehouseRole{}, naming, builder.WithPredicates(readinessChanged())).
		Named("lakehousegrant").
		Complete(r); err != nil {
		return fmt.Errorf("registering the lakehousegrant controller: %w", err)
	}

	return nil
}

// sameGrant are the other resources that declare the grant o declares.
func (r *LakehouseGrantReconciler) sameGrant(ctx context.Context, o client.Object) []reconcile.Request {
	grant, ok := o.(*raskv1alpha1.LakehouseGrant)
	if !ok {
		return nil
	}

	others, err := r.declaring(ctx, grant.Namespace, grant.Spec)
	if err != nil {
		// A map function has no error to return: the others are reconciled again on their recheck.
		logf.FromContext(ctx).Error(err, "the resources declaring a grant could not be listed", "grant", grantObject(grant.Spec))

		return nil
	}

	return requestsFor(others, grant)
}

// naming are the grant resources in o's namespace that name o: a project, warehouse or role resource.
func (r *LakehouseGrantReconciler) naming(ctx context.Context, o client.Object) []reconcile.Request {
	var listed raskv1alpha1.LakehouseGrantList
	if err := r.List(ctx, &listed, client.InNamespace(o.GetNamespace())); err != nil {
		// A map function has no error to return: the grants are reconciled again on their recheck.
		logf.FromContext(ctx).Error(err, "the grants in a namespace could not be listed", "namespace", o.GetNamespace())

		return nil
	}

	names := slices.DeleteFunc(objects(listed.Items), func(g client.Object) bool {
		grant, ok := g.(*raskv1alpha1.LakehouseGrant)

		return !ok || !slices.Contains(namedBy(grant.Spec, o), o.GetName())
	})

	return requestsOf(names)
}

// namedBy are the names of the resources of o's kind a grant's spec names.
func namedBy(spec raskv1alpha1.LakehouseGrantSpec, o client.Object) []string {
	var names []string

	switch o.(type) {
	case *raskv1alpha1.LakehouseProject:
		if spec.Target.ProjectRef != nil {
			names = append(names, spec.Target.ProjectRef.Name)
		}
	case *raskv1alpha1.LakehouseWarehouse:
		if spec.Target.WarehouseRef != nil {
			names = append(names, spec.Target.WarehouseRef.Name)
		}

		if spec.Target.Namespace != nil {
			names = append(names, spec.Target.Namespace.WarehouseRef.Name)
		}
	case *raskv1alpha1.LakehouseRole:
		if spec.RoleRef != nil {
			names = append(names, spec.RoleRef.Name)
		}
	}

	return names
}
