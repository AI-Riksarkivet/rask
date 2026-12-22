//go:build lane

package lane

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	eventsv1 "k8s.io/api/events/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/retry"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	raskv1alpha1 "rask.dev/operator/api/v1alpha1"
	"rask.dev/operator/internal/controller"
)

// The people the lane's Dex signs in, by the principal the catalog names them by.
const (
	alice = "dex~alice"
	bob   = "dex~bob"
)

// Who a project is managed by, as the catalog's read names it: git's declaration, or its own doors.
const (
	byGit   = "git"
	byDoors = "self"
)

// project is the catalog's record of a project.
type project struct {
	Project   string   `json:"project"`
	ManagedBy string   `json:"managed_by"`
	Protected bool     `json:"protected"`
	Admins    []string `json:"admins"`
}

func apply(t *testing.T, ns, name string, spec raskv1alpha1.LakehouseProjectSpec) client.ObjectKey {
	t.Helper()

	resource := &raskv1alpha1.LakehouseProject{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}, Spec: spec}
	if err := admin.Create(t.Context(), resource); err != nil {
		t.Fatalf("applying %s/%s: %v", ns, name, err)
	}

	return client.ObjectKeyFromObject(resource)
}

func edit(t *testing.T, key client.ObjectKey, change func(*raskv1alpha1.LakehouseProjectSpec)) {
	t.Helper()

	// The operator writes the resource's status meanwhile, which refuses an edit of the copy read before.
	if err := retry.RetryOnConflict(retry.DefaultBackoff, func() error {
		var resource raskv1alpha1.LakehouseProject
		if err := admin.Get(t.Context(), key, &resource); err != nil {
			return err
		}

		change(&resource.Spec)

		return admin.Update(t.Context(), &resource)
	}); err != nil {
		t.Fatalf("editing %s: %v", key, err)
	}
}

// declaring is a kind of resource that declares a catalog object, as its pointer type.
type declaring[T any] interface {
	*T
	client.Object
	Declared() *raskv1alpha1.DeclarationStatus
}

// conditionOf waits until the resource's condition of kind describes its current generation with the wanted status and
// reason.
func conditionOf[T any, P declaring[T]](t *testing.T, key client.ObjectKey, kind string, want metav1.ConditionStatus, reason string) (P, metav1.Condition) {
	t.Helper()

	deadline := time.Now().Add(settle)

	last := P(new(T))
	for time.Now().Before(deadline) {
		if err := admin.Get(t.Context(), key, last); err != nil {
			t.Fatalf("reading %s: %v", key, err)
		}

		found := meta.FindStatusCondition(last.Declared().Conditions, kind)
		if found != nil && found.Status == want && found.Reason == reason && found.ObservedGeneration == last.GetGeneration() {
			return last, *found
		}

		time.Sleep(time.Second)
	}

	t.Fatalf("%s never reported %s=%s (%s) for its generation; status: %+v", key, kind, want, reason, *last.Declared())

	return nil, metav1.Condition{}
}

// gone waits until the resource is deleted.
func gone[T any, P declaring[T]](t *testing.T, key client.ObjectKey) {
	t.Helper()

	deadline := time.Now().Add(settle)
	for time.Now().Before(deadline) {
		err := admin.Get(t.Context(), key, P(new(T)))
		if apierrors.IsNotFound(err) {
			return
		}

		if err != nil {
			t.Fatal(err)
		}

		time.Sleep(time.Second)
	}

	t.Fatalf("%s was never let go", key)
}

func remove[T any, P declaring[T]](t *testing.T, key client.ObjectKey) {
	t.Helper()

	resource := P(new(T))
	resource.SetName(key.Name)
	resource.SetNamespace(key.Namespace)

	if err := admin.Delete(t.Context(), resource); err != nil {
		t.Fatalf("deleting %s: %v", key, err)
	}
}

// call sends a request to a catalog door as the holder of token and returns its status.
func call(t *testing.T, token, method, path string, body any) int {
	t.Helper()

	return ask(t, token, method, path, body, nil)
}

// ask is call, decoding the answer, a refusal's problem included, unless into is nil.
func ask(t *testing.T, token, method, path string, body, into any) int {
	t.Helper()

	var payload bytes.Buffer
	if body != nil {
		if err := json.NewEncoder(&payload).Encode(body); err != nil {
			t.Fatal(err)
		}
	}

	req, err := http.NewRequestWithContext(t.Context(), method, catalogURL+path, &payload)
	if err != nil {
		t.Fatal(err)
	}

	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")

	answer, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, path, err)
	}
	defer closeBody(answer.Body)

	if into != nil {
		if err := json.NewDecoder(answer.Body).Decode(into); err != nil {
			t.Fatalf("decoding %s %s: %v", method, path, err)
		}
	}

	return answer.StatusCode
}

// projectOf is the catalog's record of project id, or nil where it holds none.
func projectOf(t *testing.T, id string) *project {
	t.Helper()

	var record project

	switch status := catalogGet(t, "/management/v1/projects/"+id, &record); status {
	case http.StatusOK:
		return &record
	case http.StatusNotFound:
		return nil
	default:
		t.Fatalf("reading project %s answered %d", id, status)

		return nil
	}
}

func TestADeclaredProjectKeepsItsAdminsAndProtectionAndNeverLosesItsLastAdmin(t *testing.T) {
	t.Parallel()
	key := apply(t, namespace, "administered", raskv1alpha1.LakehouseProjectSpec{
		ID: "lane-administered", Admins: []string{alice, bob}, Protected: true,
	})
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	held := projectOf(t, "lane-administered")
	if held == nil || !held.Protected || !slices.Contains(held.Admins, alice) || !slices.Contains(held.Admins, bob) {
		t.Fatalf("the catalog holds %+v, want lane-administered protected and administered by %s and %s", held, alice, bob)
	}

	edit(t, key, func(spec *raskv1alpha1.LakehouseProjectSpec) { spec.Admins = nil })

	_, ready := conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonRefused)
	if !strings.Contains(ready.Message, "problems/") {
		t.Errorf("Ready message %q is not the catalog's problem type and detail", ready.Message)
	}

	if left := projectOf(t, "lane-administered"); left == nil || len(left.Admins) != 1 {
		t.Errorf("the catalog holds %+v, want the project left with exactly one administrator", left)
	}
}

func TestASecondResourceDeclaringAnIdReportsConflictAndChangesNothing(t *testing.T) {
	t.Parallel()
	first := apply(t, namespace, "twice-first", raskv1alpha1.LakehouseProjectSpec{ID: "lane-twice", Admins: []string{alice}})
	conditionOf[raskv1alpha1.LakehouseProject](t, first, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	second := apply(t, namespace, "twice-second", raskv1alpha1.LakehouseProjectSpec{
		ID: "lane-twice", Admins: []string{bob}, Protected: true,
	})

	_, conflict := conditionOf[raskv1alpha1.LakehouseProject](t, second, controller.ConditionConflict, metav1.ConditionTrue, controller.ReasonDeclaredElsewhere)
	if !strings.Contains(conflict.Message, "twice-first") {
		t.Errorf("Conflict message %q does not name the resource that holds the id", conflict.Message)
	}

	held := projectOf(t, "lane-twice")
	if held == nil || held.Protected || slices.Contains(held.Admins, bob) {
		t.Fatalf("the catalog holds %+v, want lane-twice as the first resource declares it", held)
	}

	// The holder's deletion leaves the project git's for the next resource to take, whatever its policy says.
	remove[raskv1alpha1.LakehouseProject](t, first)
	gone[raskv1alpha1.LakehouseProject](t, first)
	conditionOf[raskv1alpha1.LakehouseProject](t, second, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	if held := projectOf(t, "lane-twice"); held == nil || !held.Protected || held.ManagedBy != byGit || !slices.Equal(held.Admins, []string{bob}) {
		t.Errorf("the catalog holds %+v, want lane-twice git's, protected and administered by %s alone", held, bob)
	}
}

func TestAnExistingProjectIsTakenOnlyWhenTheResourceAdoptsIt(t *testing.T) {
	t.Parallel()

	if status := call(t, auditorToken, http.MethodPost, "/management/v1/projects", map[string]string{"id": "lane-existing"}); status != http.StatusOK {
		t.Fatalf("making lane-existing at its door answered %d", status)
	}

	key := apply(t, namespace, "existing", raskv1alpha1.LakehouseProjectSpec{ID: "lane-existing"})
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionConflict, metav1.ConditionTrue, controller.ReasonNotDeclaredByGit)

	if held := projectOf(t, "lane-existing"); held == nil || held.ManagedBy != byDoors {
		t.Fatalf("the catalog holds %+v, want lane-existing still its doors'", held)
	}

	edit(t, key, func(spec *raskv1alpha1.LakehouseProjectSpec) { spec.Adopt = true })
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	if held := projectOf(t, "lane-existing"); held == nil || held.ManagedBy != byGit {
		t.Errorf("the catalog holds %+v, want lane-existing managed by git", held)
	}
}

func TestAChangeBehindTheDeclarationIsReportedThenCorrected(t *testing.T) {
	t.Parallel()
	key := apply(t, namespace, "drifting", raskv1alpha1.LakehouseProjectSpec{ID: "lane-drifting", Admins: []string{alice, bob}})
	declared, _ := conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	revoke := map[string]string{"user": alice, relationKey: "admin"}
	if status := call(t, memberToken, http.MethodDelete, "/management/v1/projects/lane-drifting/members", revoke); status != http.StatusOK {
		t.Fatalf("%s's revoke of %s at the members door answered %d", bob, alice, status)
	}

	deadline := time.Now().Add(settle)
	for time.Now().Before(deadline) {
		held := projectOf(t, "lane-drifting")
		if note, found := driftNoted(t, key); found && held != nil && slices.Contains(held.Admins, alice) {
			if !strings.Contains(note, alice) {
				t.Errorf("the drift recorded %q, which does not name %s", note, alice)
			}

			var resource raskv1alpha1.LakehouseProject
			if err := admin.Get(t.Context(), key, &resource); err != nil {
				t.Fatal(err)
			}

			if resource.Generation != declared.Generation {
				t.Errorf("the resource moved from generation %d to %d", declared.Generation, resource.Generation)
			}

			_, drifted := conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionDrifted, metav1.ConditionFalse, controller.ReasonCorrected)
			if !strings.Contains(drifted.Message, alice) {
				t.Errorf("Drifted says %q, which does not name %s", drifted.Message, alice)
			}

			return
		}

		time.Sleep(time.Second)
	}

	t.Fatalf("the operator never reported and corrected %s's revoke of %s on lane-drifting", bob, alice)
}

// driftRecorded waits for the Drifted event on the resource and returns its note: the recorder sends an event in a
// goroutine of its own, so the condition can be read before the event exists.
func driftRecorded(t *testing.T, key client.ObjectKey) string {
	t.Helper()

	for deadline := time.Now().Add(settle); time.Now().Before(deadline); time.Sleep(time.Second) {
		if note, found := driftNoted(t, key); found {
			return note
		}
	}

	t.Fatalf("the operator recorded no Drifted event on %s within %s", key, settle)

	return ""
}

// driftNoted is the note of the Drifted event the operator recorded on the resource, if any.
func driftNoted(t *testing.T, key client.ObjectKey) (string, bool) {
	t.Helper()

	var recorded eventsv1.EventList
	if err := admin.List(t.Context(), &recorded, client.InNamespace(key.Namespace)); err != nil {
		t.Fatal(err)
	}

	for _, e := range recorded.Items {
		if e.Regarding.Name == key.Name && e.Reason == controller.ConditionDrifted {
			return e.Note, true
		}
	}

	return "", false
}

func TestDeletingARetainingResourceReleasesItsProject(t *testing.T) {
	t.Parallel()
	key := apply(t, namespace, "retained", raskv1alpha1.LakehouseProjectSpec{ID: "lane-retained", Admins: []string{alice}})
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	// Another team's resource naming the same id, which would administer and delete it.
	intruder := apply(t, neighbour, "retained", raskv1alpha1.LakehouseProjectSpec{
		ID: "lane-retained", Admins: []string{bob}, DeletionPolicy: raskv1alpha1.DeletionPolicyDelete,
	})
	conditionOf[raskv1alpha1.LakehouseProject](t, intruder, controller.ConditionConflict, metav1.ConditionTrue, controller.ReasonDeclaredElsewhere)

	remove[raskv1alpha1.LakehouseProject](t, key)
	gone[raskv1alpha1.LakehouseProject](t, key)

	if held := projectOf(t, "lane-retained"); held == nil || held.ManagedBy != byDoors {
		t.Errorf("the catalog holds %+v, want lane-retained standing and released to its doors", held)
	}

	// Released, the project is not the other team's to take without adopting it, and its deletion ends nothing.
	conditionOf[raskv1alpha1.LakehouseProject](t, intruder, controller.ConditionConflict, metav1.ConditionTrue, controller.ReasonNotDeclaredByGit)
	remove[raskv1alpha1.LakehouseProject](t, intruder)
	gone[raskv1alpha1.LakehouseProject](t, intruder)

	if held := projectOf(t, "lane-retained"); held == nil || held.ManagedBy != byDoors || slices.Contains(held.Admins, bob) {
		t.Errorf("the catalog holds %+v, want lane-retained standing, its doors' and administered without bob", held)
	}
}

func TestDeletingADeletingResourceRemovesOnlyAnEmptyUnprotectedProject(t *testing.T) {
	t.Parallel()
	removed := apply(t, namespace, "deleted", raskv1alpha1.LakehouseProjectSpec{
		ID: "lane-deleted", Admins: []string{alice}, DeletionPolicy: raskv1alpha1.DeletionPolicyDelete,
	})
	kept := apply(t, namespace, "protected", raskv1alpha1.LakehouseProjectSpec{
		ID: "lane-protected", Admins: []string{alice}, Protected: true, DeletionPolicy: raskv1alpha1.DeletionPolicyDelete,
	})
	conditionOf[raskv1alpha1.LakehouseProject](t, removed, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)
	conditionOf[raskv1alpha1.LakehouseProject](t, kept, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	remove[raskv1alpha1.LakehouseProject](t, removed)
	remove[raskv1alpha1.LakehouseProject](t, kept)
	gone[raskv1alpha1.LakehouseProject](t, removed)

	if held := projectOf(t, "lane-deleted"); held != nil {
		t.Errorf("the catalog still holds %+v after its resource was deleted with Delete", held)
	}

	_, ready := conditionOf[raskv1alpha1.LakehouseProject](t, kept, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonRefused)
	if !strings.Contains(ready.Message, "problems/") {
		t.Errorf("Ready message %q is not the catalog's problem type and detail", ready.Message)
	}

	if held := projectOf(t, "lane-protected"); held == nil || !held.Protected || held.ManagedBy != byGit {
		t.Errorf("the catalog holds %+v, want lane-protected standing, protected and git's", held)
	}

	// Unprotected in git, the project is deleted on the delete that was refused, without force.
	edit(t, kept, func(spec *raskv1alpha1.LakehouseProjectSpec) { spec.Protected = false })
	gone[raskv1alpha1.LakehouseProject](t, kept)

	if held := projectOf(t, "lane-protected"); held != nil {
		t.Errorf("the catalog still holds %+v after its declaration was unprotected", held)
	}
}

func TestTheIdIsFixedAfterCreation(t *testing.T) {
	t.Parallel()
	key := apply(t, elsewhere, "fixed", raskv1alpha1.LakehouseProjectSpec{ID: "lane-fixed"})

	var resource raskv1alpha1.LakehouseProject
	if err := admin.Get(t.Context(), key, &resource); err != nil {
		t.Fatal(err)
	}

	resource.Spec.ID = "lane-moved"

	err := admin.Update(t.Context(), &resource)
	if !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), "id is fixed after creation") {
		t.Errorf("an edit of the id answered %v, want the schema's refusal", err)
	}
}

// cutOff is the namespace a second operator watches, against a catalog the test takes away and gives back.
const cutOff = "cut-off"

func TestAResourceSaysWhetherTheCatalogAnswersAndIsTriedAgainWithinTheRecheck(t *testing.T) {
	t.Parallel()

	doors := catalogBehindASwitch(t)

	layOutNamespace(t, cutOff)
	logged := startOperator(t, cutOff, doors.url, "")

	key := apply(t, cutOff, "waiting", raskv1alpha1.LakehouseProjectSpec{ID: "lane-waiting", Admins: []string{alice}})
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonCatalogUnreachable)
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionCatalogAnswered, metav1.ConditionFalse, controller.ReasonCatalogUnreachable)

	doors.open.Store(true)
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionCatalogAnswered, metav1.ConditionTrue, controller.ReasonAnswered)

	before, cut := logged.count(reconcilerError), time.Now()

	doors.open.Store(false)

	// What the catalog last answered stands, so nothing that names the project stops on an outage.
	held, _ := conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionCatalogAnswered, metav1.ConditionFalse, controller.ReasonCatalogUnreachable)
	if !meta.IsStatusConditionTrue(held.Status.Conditions, controller.ConditionReady) {
		t.Errorf("the outage left the conditions %+v, want Ready as it was", held.Status.Conditions)
	}

	remove[raskv1alpha1.LakehouseProject](t, key)
	triedWithinTheRecheck(t, logged, before, cut)

	if err := admin.Get(t.Context(), key, held); err != nil || !controllerutil.ContainsFinalizer(held, controller.ProjectFinalizer) {
		t.Fatalf("the deleted resource reads %v with finalizers %v, want it kept until its project is released", err, held.Finalizers)
	}

	doors.open.Store(true)
	gone[raskv1alpha1.LakehouseProject](t, key)

	if released := projectOf(t, "lane-waiting"); released == nil || released.ManagedBy != byDoors {
		t.Errorf("the catalog holds %+v, want lane-waiting released to its doors", released)
	}
}

// triedWithinTheRecheck waits for the sixteenth failed try since cut. A wait that doubled without a bound would reach it
// after nearly three minutes; bounded by the lane's recheck of 3 s, it comes within half a minute.
func triedWithinTheRecheck(t *testing.T, logged *operatorLog, before int, cut time.Time) {
	t.Helper()

	const tries = 16

	for logged.count(reconcilerError)-before < tries {
		if time.Since(cut) > time.Minute {
			t.Fatalf("the operator tried %d times in a minute, want %d", logged.count(reconcilerError)-before, tries)
		}

		time.Sleep(time.Second)
	}
}

// switchedCatalog is the lane's catalog at an address of its own, which answers only while open.
type switchedCatalog struct {
	url  string
	open atomic.Bool
}

func catalogBehindASwitch(t *testing.T) *switchedCatalog {
	t.Helper()

	target, err := url.Parse(catalogURL)
	if err != nil {
		t.Fatal(err)
	}

	forward := &httputil.ReverseProxy{Rewrite: func(r *httputil.ProxyRequest) { r.SetURL(target) }}
	doors := &switchedCatalog{}
	served := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !doors.open.Load() {
			// Drops the connection with no answer.
			panic(http.ErrAbortHandler)
		}

		forward.ServeHTTP(w, r)
	}))
	t.Cleanup(served.Close)

	doors.url = served.URL

	return doors
}

// leaving is a tenant's namespace that is deleted while its resources still stand.
const leaving = "leaving"

// The API server refuses to remake the Role of a namespace being deleted, so only a right held across the cluster lets
// the operator finish. The lane runs no namespace controller: the test removes what that controller would.
func TestANamespaceDeletedBeforeItsResourcesIsFinishedUnderATemporaryClusterRole(t *testing.T) {
	t.Parallel()
	layOutNamespace(t, "leaving-operator")
	layOutNamespace(t, leaving)
	logged := startOperator(t, "leaving-operator", catalogURL, `{"leaving": {"projects": ["lane-leaving"], "warehouses": ["lane-leaving"]}}`)

	project := apply(t, leaving, "tenant", raskv1alpha1.LakehouseProjectSpec{ID: "lane-leaving", Admins: []string{alice}})
	warehouse := applyWarehouse(t, leaving, "tenant", ofProject("tenant", "lane-leaving"))
	warehouseReady(t, warehouse)

	role := metav1.ObjectMeta{Name: operatorAccount, Namespace: leaving}
	for _, o := range []client.Object{
		&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: leaving}},
		&rbacv1.RoleBinding{ObjectMeta: role},
		&rbacv1.Role{ObjectMeta: role},
	} {
		if err := admin.Delete(t.Context(), o); err != nil {
			t.Fatalf("deleting %T %s: %v", o, o.GetName(), err)
		}
	}

	before := logged.count(reconcilerError)

	remove[raskv1alpha1.LakehouseWarehouse](t, warehouse)
	remove[raskv1alpha1.LakehouseProject](t, project)
	refusedByTheAPIServer(t, logged, before)

	if held := projectOf(t, "lane-leaving"); held == nil || held.ManagedBy != byGit {
		t.Fatalf("the catalog holds %+v, want lane-leaving still git's while its resource cannot go", held)
	}

	if err := bindChartRole(t.Context(), leaving); !apierrors.HasStatusCause(err, corev1.NamespaceTerminatingCause) {
		t.Fatalf("remaking the Role answered %v, want the refusal of a namespace being deleted", err)
	}

	name := metav1.ObjectMeta{Name: "rask-operator-finishing"}
	finishing := []client.Object{
		&rbacv1.ClusterRole{ObjectMeta: name, Rules: chartRules},
		&rbacv1.ClusterRoleBinding{
			ObjectMeta: name,
			RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: name.Name},
			Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: operatorAccount, Namespace: namespace}},
		},
	}

	for _, o := range finishing {
		if err := admin.Create(t.Context(), o); err != nil {
			t.Fatal(err)
		}

		t.Cleanup(func() {
			if err := admin.Delete(context.Background(), o); err != nil {
				t.Errorf("taking %T %s back: %v", o, o.GetName(), err)
			}
		})
	}

	gone[raskv1alpha1.LakehouseWarehouse](t, warehouse)
	gone[raskv1alpha1.LakehouseProject](t, project)

	if held := projectOf(t, "lane-leaving"); held == nil || held.ManagedBy != byDoors {
		t.Errorf("the catalog holds %+v, want lane-leaving standing and released to its doors", held)
	}

	if held := warehouseOf(t, "lane-leaving"); held == nil || held.ManagedBy != byDoors {
		t.Errorf("the catalog holds %+v, want warehouse lane-leaving standing and released to its doors", held)
	}
}

// refusedByTheAPIServer waits until reconciles have failed on the operator's missing rights.
func refusedByTheAPIServer(t *testing.T, logged *operatorLog, before int) {
	t.Helper()

	for deadline := time.Now().Add(settle); time.Now().Before(deadline); time.Sleep(time.Second) {
		if logged.count(reconcilerError)-before >= 4 && logged.count("is forbidden") > 0 {
			return
		}
	}

	t.Fatal("the operator never failed on the Role its namespace had lost")
}

// reconcilerError is what the controller logs each time a reconcile returns an error and is put back on its backoff.
const reconcilerError = "Reconciler error"

// operatorLog keeps what a second operator process writes and passes it on to the lane's log.
type operatorLog struct {
	mu      sync.Mutex
	written strings.Builder
}

func (l *operatorLog) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()

	l.written.Write(p)

	return os.Stderr.Write(p)
}

// count is how many times the process has logged message.
func (l *operatorLog) count(message string) int {
	l.mu.Lock()
	defer l.mu.Unlock()

	return strings.Count(l.written.String(), message)
}

// layOutNamespace makes a namespace with the chart's Role in it.
func layOutNamespace(t *testing.T, name string) {
	t.Helper()

	if err := admin.Create(t.Context(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: name}}); err != nil {
		t.Fatal(err)
	}

	if err := bindChartRole(t.Context(), name); err != nil {
		t.Fatal(err)
	}
}

// probePort is held by the one operator process that may run beside the lane's own: each serves its probes on the port the
// chart names.
var probePort sync.Mutex

// startOperator runs the operator's binary as the release of namespace own against the catalog at doors, watching the
// namespaces of watch (RASK_WATCH, or empty for its own alone) until the test ends, and returns its log.
func startOperator(t *testing.T, own, doors, watch string) *operatorLog {
	t.Helper()
	probePort.Lock()
	t.Cleanup(probePort.Unlock)

	dir := t.TempDir()
	binary := filepath.Join(dir, "operator")

	build := exec.CommandContext(t.Context(), "go", "build", "-o", binary, "./cmd/operator") //nolint:gosec // G204: the toolchain, building this module's own command into the test's directory

	build.Dir = "../.."
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("building the operator: %v\n%s", err, out)
	}

	kubeconfig := filepath.Join(dir, "kubeconfig")
	if err := os.WriteFile(kubeconfig, fmt.Appendf(nil, `apiVersion: v1
kind: Config
clusters: [{name: lane, cluster: {server: %q, certificate-authority: %q}}]
users: [{name: operator, user: {token: %q}}]
contexts: [{name: lane, context: {cluster: lane, user: operator}}]
current-context: lane
`, kubeURL, filepath.Join(pki, "ca.crt"), kubeToken), 0o600); err != nil {
		t.Fatal(err)
	}

	operator := exec.CommandContext(t.Context(), binary) //nolint:gosec // G204: the binary this test just built
	operator.Env = []string{
		"KUBECONFIG=" + kubeconfig,
		"RASK_CATALOG_URL=" + doors,
		"RASK_CATALOG_TOKEN_FILE=" + catalogTokenFile,
		"POD_NAMESPACE=" + own,
		"RASK_WATCH=" + watch,
		"RASK_RECHECK_SECONDS=3",
		"HOME=" + dir,
	}
	logged := &operatorLog{}
	operator.Stdout, operator.Stderr = logged, logged
	operator.Cancel = func() error { return operator.Process.Signal(syscall.SIGTERM) }
	operator.WaitDelay = 10 * time.Second

	if err := operator.Start(); err != nil {
		t.Fatalf("starting the operator: %v", err)
	}

	t.Cleanup(func() {
		// The test's end stops the process, so an error here is expected.
		if err := operator.Wait(); err != nil {
			t.Logf("the operator of %s stopped: %v", own, err)
		}
	})

	return logged
}
