//go:build lane

package lane

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	eventsv1 "k8s.io/api/events/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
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

	var resource raskv1alpha1.LakehouseProject
	if err := admin.Get(t.Context(), key, &resource); err != nil {
		t.Fatal(err)
	}

	change(&resource.Spec)

	if err := admin.Update(t.Context(), &resource); err != nil {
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

// unreachable is the namespace a second operator watches, against a catalog address nothing serves.
const unreachable = "unreachable"

func TestAResourceWaitsWhileTheCatalogIsUnreachableAndKeepsItsFinalizer(t *testing.T) {
	t.Parallel()
	logged := startOperatorAgainstNoCatalog(t)

	key := apply(t, unreachable, "waiting", raskv1alpha1.LakehouseProjectSpec{ID: "lane-waiting"})
	waiting, _ := conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonCatalogUnreachable)

	if !controllerutil.ContainsFinalizer(waiting, controller.ProjectFinalizer) {
		t.Fatalf("a waiting resource carries finalizers %v, want %s", waiting.Finalizers, controller.ProjectFinalizer)
	}

	remove[raskv1alpha1.LakehouseProject](t, key)
	t.Cleanup(func() { letGoOf(t, key) })

	// Count retries, not seconds: the backoff grows with every failure, so how many fall in a fixed window varies.
	deadline := time.Now().Add(settle)
	before := logged.count(reconcilerError)

	for logged.count(reconcilerError)-before < 3 {
		var resource raskv1alpha1.LakehouseProject
		if err := admin.Get(t.Context(), key, &resource); err != nil {
			t.Fatalf("a resource whose project the operator could not release was let go: %v", err)
		}

		if time.Now().After(deadline) {
			t.Fatalf("the operator tried the release %d times, want it retried on its backoff", logged.count(reconcilerError)-before)
		}

		time.Sleep(time.Second)
	}
}

// reconcilerError is what the controller logs each time a reconcile returns an error and is put back on its backoff.
const reconcilerError = "Reconciler error"

// letGoOf removes every finalizer from a resource the test leaves, so its namespace holds nothing terminating.
func letGoOf(t *testing.T, key client.ObjectKey) {
	t.Helper()

	var resource raskv1alpha1.LakehouseProject
	if err := admin.Get(context.Background(), key, &resource); err != nil {
		t.Logf("reading %s to let it go: %v", key, client.IgnoreNotFound(err))

		return
	}

	resource.Finalizers = nil
	if err := client.IgnoreNotFound(admin.Update(context.Background(), &resource)); err != nil {
		t.Logf("letting %s go: %v", key, err)
	}
}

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

// startOperatorAgainstNoCatalog runs the operator's binary in a namespace of its own, against a catalog address nothing
// listens on, until the test ends, and returns its log.
func startOperatorAgainstNoCatalog(t *testing.T) *operatorLog {
	t.Helper()

	if err := admin.Create(t.Context(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: unreachable}}); err != nil {
		t.Fatal(err)
	}

	var rules rbacv1.Role
	if err := admin.Get(t.Context(), client.ObjectKey{Namespace: namespace, Name: operatorAccount}, &rules); err != nil {
		t.Fatal(err)
	}

	role := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: operatorAccount, Namespace: unreachable}, Rules: rules.Rules}
	binding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: operatorAccount, Namespace: unreachable},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: operatorAccount},
		Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: operatorAccount, Namespace: namespace}},
	}

	for _, o := range []client.Object{role, binding} {
		if err := admin.Create(t.Context(), o); err != nil {
			t.Fatal(err)
		}
	}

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
		// Nothing listens on the discard port, so every call is refused before it reaches a catalog.
		"RASK_CATALOG_URL=http://127.0.0.1:9",
		"RASK_CATALOG_TOKEN_FILE=" + catalogTokenFile,
		"POD_NAMESPACE=" + unreachable,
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
			t.Logf("the operator against no catalog stopped: %v", err)
		}
	})

	return logged
}
