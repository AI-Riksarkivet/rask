//go:build lane

package lane

import (
	"net/http"
	"strings"
	"testing"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/controller"
)

// warehouse is the catalog's read of a warehouse, as the lane's estate admin reads it.
type warehouse struct {
	ID            string `json:"id"`
	Project       string `json:"project"`
	Bucket        string `json:"bucket"`
	Status        string `json:"status"`
	Protected     bool   `json:"protected"`
	ManagedBy     string `json:"managed_by"`
	CreatedAt     string `json:"created_at"`
	DeleteProfile *struct {
		Mode      string   `json:"mode"`
		GraceDays *float64 `json:"grace_days"`
	} `json:"delete_profile"`
}

// The statuses a warehouse's read names.
const (
	serving     = "active"
	deactivated = "deactivated"
)

// doorProject is a project made at its doors, which a resource adopts.
const doorProject = "lane-wh-door-project"

// warehouseOf is the catalog's record of warehouse id as the estate admin reads it, or nil where it holds none. The
// estate admin administers every project these tests declare, and the read door answers a warehouse that does not
// stand 403 to a caller holding no grant on it, as it answers one the caller may not see.
func warehouseOf(t *testing.T, id string) *warehouse {
	t.Helper()

	var record warehouse

	switch status := catalogGet(t, "/management/v1/warehouses/"+id, &record); status {
	case http.StatusOK:
		return &record
	case http.StatusNotFound, http.StatusForbidden:
		return nil
	default:
		t.Fatalf("reading warehouse %s answered %d", id, status)

		return nil
	}
}

// declareProject applies a LakehouseProject administered by alice and waits until it is Ready.
func declareProject(t *testing.T, ns, name, id string) {
	t.Helper()

	key := apply(t, ns, name, raskv1alpha1.LakehouseProjectSpec{ID: id, Admins: []string{alice}})
	conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)
}

// applyWarehouse creates a LakehouseWarehouse of spec in ns and returns its key.
func applyWarehouse(t *testing.T, ns, name string, spec raskv1alpha1.LakehouseWarehouseSpec) client.ObjectKey {
	t.Helper()

	resource := &raskv1alpha1.LakehouseWarehouse{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}, Spec: spec}
	if err := admin.Create(t.Context(), resource); err != nil {
		t.Fatalf("applying %s/%s: %v", ns, name, err)
	}

	return client.ObjectKeyFromObject(resource)
}

// editWarehouse changes a warehouse resource's spec as a team's next commit does.
func editWarehouse(t *testing.T, key client.ObjectKey, change func(*raskv1alpha1.LakehouseWarehouseSpec)) {
	t.Helper()

	if err := tryEditWarehouse(t, key, change); err != nil {
		t.Fatalf("editing %s: %v", key, err)
	}
}

// tryEditWarehouse is editWarehouse answering the API server's refusal of the edit.
func tryEditWarehouse(t *testing.T, key client.ObjectKey, change func(*raskv1alpha1.LakehouseWarehouseSpec)) error {
	t.Helper()

	var resource raskv1alpha1.LakehouseWarehouse
	if err := admin.Get(t.Context(), key, &resource); err != nil {
		t.Fatal(err)
	}

	change(&resource.Spec)

	return admin.Update(t.Context(), &resource)
}

// warehouseReady waits until the warehouse resource reports Ready for its generation.
func warehouseReady(t *testing.T, key client.ObjectKey) {
	t.Helper()
	conditionOf[raskv1alpha1.LakehouseWarehouse](t, key, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)
}

// ofProject is a warehouse resource's spec in the project resource named project, on a bucket of its own.
func ofProject(project, id string) raskv1alpha1.LakehouseWarehouseSpec {
	return raskv1alpha1.LakehouseWarehouseSpec{ProjectRef: raskv1alpha1.ProjectReference{Name: project}, ID: id, Bucket: id, Active: true}
}

func TestADeclaredWarehouseIsMadeWithItsSettingsAndReady(t *testing.T) {
	t.Parallel()
	declareProject(t, namespace, "made-home", "lane-wh-made-project")

	spec := ofProject("made-home", "lane-wh-made")
	spec.Bucket = "lane-wh-made-bucket"
	spec.Active = false
	spec.Protected = true
	spec.DeleteProfile = &raskv1alpha1.DeleteProfile{Mode: raskv1alpha1.DeleteModeSoft, GraceDays: ptr.To[int32](2)}
	warehouseReady(t, applyWarehouse(t, namespace, "made", spec))

	held := warehouseOf(t, "lane-wh-made")
	if held == nil || held.Project != "lane-wh-made-project" || held.Bucket != "lane-wh-made-bucket" || held.ManagedBy != byGit ||
		held.Status != deactivated || !held.Protected || held.DeleteProfile == nil || held.DeleteProfile.Mode != "soft" ||
		held.DeleteProfile.GraceDays == nil || *held.DeleteProfile.GraceDays != 2 {
		t.Errorf("the catalog holds %+v, want lane-wh-made git's, in lane-wh-made-project on lane-wh-made-bucket, deactivated, "+
			"protected and soft for 2 days", held)
	}
}

func TestAWarehouseWaitsForAReadyProjectDeclaredInItsOwnNamespace(t *testing.T) {
	t.Parallel()
	// Another team's project, Ready under the name this team's warehouse refers to.
	declareProject(t, neighbour, "waited-home", "lane-wh-neighbours")

	waiting := applyWarehouse(t, namespace, "waiting", ofProject("waited-home", "lane-wh-waiting"))
	_, missing := conditionOf[raskv1alpha1.LakehouseWarehouse](t, waiting, controller.ConditionWaiting, metav1.ConditionTrue, controller.ReasonProjectMissing)
	conditionOf[raskv1alpha1.LakehouseWarehouse](t, waiting, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonWaiting)

	if !strings.Contains(missing.Message, "waited-home") {
		t.Errorf("Waiting says %q, which does not name the project resource it waits for", missing.Message)
	}

	refusedHome := apply(t, namespace, "refused-home", raskv1alpha1.LakehouseProjectSpec{ID: "Lane_Refused_Home!"})
	conditionOf[raskv1alpha1.LakehouseProject](t, refusedHome, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonRefused)

	notReady := applyWarehouse(t, namespace, "not-ready", ofProject("refused-home", "lane-wh-not-ready"))
	conditionOf[raskv1alpha1.LakehouseWarehouse](t, notReady, controller.ConditionWaiting, metav1.ConditionTrue, controller.ReasonProjectNotReady)

	for _, id := range []string{"lane-wh-waiting", "lane-wh-not-ready"} {
		if held := warehouseOf(t, id); held != nil {
			t.Errorf("the catalog holds %+v, made for a resource whose project is not Ready in its namespace", held)
		}
	}

	declareProject(t, namespace, "waited-home", "lane-wh-own")
	warehouseReady(t, waiting)
	conditionOf[raskv1alpha1.LakehouseWarehouse](t, waiting, controller.ConditionWaiting, metav1.ConditionFalse, controller.ReasonProjectReady)

	if held := warehouseOf(t, "lane-wh-waiting"); held == nil || held.Project != "lane-wh-own" {
		t.Errorf("the catalog holds %+v, want lane-wh-waiting in lane-wh-own, the project its own namespace declares", held)
	}
}

func TestAWarehouseChangesWithItsResourceAndAChangeBehindItIsCorrected(t *testing.T) {
	t.Parallel()
	declareProject(t, namespace, "changing-home", "lane-wh-changing-project")

	key := applyWarehouse(t, namespace, "changing", ofProject("changing-home", "lane-wh-changing"))
	warehouseReady(t, key)

	editWarehouse(t, key, func(spec *raskv1alpha1.LakehouseWarehouseSpec) {
		spec.Active = false
		spec.Protected = true
		spec.DeleteProfile = &raskv1alpha1.DeleteProfile{Mode: raskv1alpha1.DeleteModeHard}
	})

	warehouseReady(t, key)

	held := warehouseOf(t, "lane-wh-changing")
	if held == nil || held.Status != deactivated || !held.Protected || held.DeleteProfile == nil || held.DeleteProfile.Mode != "hard" {
		t.Fatalf("the catalog holds %+v, want lane-wh-changing deactivated, protected and hard", held)
	}

	// A change git did not make, at the activate door with the operator's own token: the one identity besides the
	// warehouse's doors' own callers that may change a warehouse git declares.
	if status := call(t, catalogToken, http.MethodPost, "/management/v1/warehouses/lane-wh-changing/activate", nil); status != http.StatusOK {
		t.Fatalf("activating lane-wh-changing behind its declaration answered %d", status)
	}

	activationCorrected(t, key, "lane-wh-changing")
}

// activationCorrected waits until the operator has recorded the activation of warehouse id behind its declaration, as
// a Drifted event and condition naming its active state, and deactivated it again.
func activationCorrected(t *testing.T, key client.ObjectKey, id string) {
	t.Helper()

	deadline := time.Now().Add(settle)
	for time.Now().Before(deadline) {
		held := warehouseOf(t, id)
		if note, found := driftNoted(t, key); found && held != nil && held.Status == deactivated {
			if !strings.Contains(note, "active") {
				t.Errorf("the drift recorded %q, which does not name the warehouse's active state", note)
			}

			_, drifted := conditionOf[raskv1alpha1.LakehouseWarehouse](t, key, controller.ConditionDrifted, metav1.ConditionFalse, controller.ReasonCorrected)
			if !strings.Contains(drifted.Message, "active") {
				t.Errorf("Drifted says %q, which does not name the warehouse's active state", drifted.Message)
			}

			return
		}

		time.Sleep(time.Second)
	}

	t.Fatalf("the operator never reported and corrected the activation of %s", id)
}

func TestAnExistingWarehouseIsAdoptedOnlyIntoItsOwnProject(t *testing.T) {
	t.Parallel()

	// A project and two warehouses made at their doors, in that order.
	for _, made := range []struct {
		path string
		body map[string]string
	}{
		{"/management/v1/projects", map[string]string{"id": doorProject}},
		{"/management/v1/warehouses", map[string]string{"id": "lane-wh-door", "project": doorProject, "bucket": "lane-wh-door"}},
		{"/management/v1/warehouses", map[string]string{"id": "lane-wh-kept", "project": doorProject, "bucket": "lane-wh-kept"}},
	} {
		if status := call(t, auditorToken, http.MethodPost, made.path, made.body); status != http.StatusOK {
			t.Fatalf("POST %s %v at its door answered %d", made.path, made.body, status)
		}
	}

	home := apply(t, namespace, "door-home", raskv1alpha1.LakehouseProjectSpec{ID: doorProject, Admins: []string{alice}, Adopt: true})
	conditionOf[raskv1alpha1.LakehouseProject](t, home, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	key := applyWarehouse(t, namespace, "door", ofProject("door-home", "lane-wh-door"))
	conditionOf[raskv1alpha1.LakehouseWarehouse](t, key, controller.ConditionConflict, metav1.ConditionTrue, controller.ReasonNotDeclaredByGit)

	if held := warehouseOf(t, "lane-wh-door"); held == nil || held.ManagedBy != byDoors {
		t.Fatalf("the catalog holds %+v, want lane-wh-door still its doors'", held)
	}

	editWarehouse(t, key, func(spec *raskv1alpha1.LakehouseWarehouseSpec) { spec.Adopt = true })

	warehouseReady(t, key)

	if held := warehouseOf(t, "lane-wh-door"); held == nil || held.ManagedBy != byGit {
		t.Errorf("the catalog holds %+v, want lane-wh-door managed by git", held)
	}

	// Adopting into another project is refused whole: the warehouse stays its doors' and its project's.
	declareProject(t, namespace, "adopter-home", "lane-wh-adopter")

	adopting := ofProject("adopter-home", "lane-wh-kept")
	adopting.Adopt = true
	moving := applyWarehouse(t, namespace, "moving", adopting)

	_, ready := conditionOf[raskv1alpha1.LakehouseWarehouse](t, moving, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonRefused)
	if !strings.Contains(ready.Message, "problems/") || !strings.Contains(ready.Message, "another project") {
		t.Errorf("Ready message %q is not the catalog's refusal of a warehouse of another project", ready.Message)
	}

	if held := warehouseOf(t, "lane-wh-kept"); held == nil || held.ManagedBy != byDoors || held.Project != doorProject {
		t.Errorf("the catalog holds %+v, want lane-wh-kept its doors' in lane-wh-door-project", held)
	}
}

func TestAWarehousesIdProjectAndBucketAreFixedAfterCreation(t *testing.T) {
	t.Parallel()
	key := applyWarehouse(t, elsewhere, "fixed-warehouse", ofProject("fixed-home", "lane-wh-fixed"))

	for field, change := range map[string]func(*raskv1alpha1.LakehouseWarehouseSpec){
		"id":         func(spec *raskv1alpha1.LakehouseWarehouseSpec) { spec.ID = "lane-wh-moved" },
		"projectRef": func(spec *raskv1alpha1.LakehouseWarehouseSpec) { spec.ProjectRef.Name = "another-home" },
		"bucket":     func(spec *raskv1alpha1.LakehouseWarehouseSpec) { spec.Bucket = "lane-wh-moved" },
	} {
		err := tryEditWarehouse(t, key, change)
		if !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), field+" is fixed after creation") {
			t.Errorf("an edit of the %s answered %v, want the schema's refusal", field, err)
		}
	}
}

func TestDeletingAWarehouseResourceRetainsItOrDeletesOnlyAnEmptyUnprotectedWarehouse(t *testing.T) {
	t.Parallel()
	declareProject(t, namespace, "ending-home", "lane-wh-ending-project")

	retained := applyWarehouse(t, namespace, "retained-warehouse", ofProject("ending-home", "lane-wh-retained"))
	deleting := ofProject("ending-home", "lane-wh-deleted")
	deleting.Protected = true
	deleting.DeletionPolicy = raskv1alpha1.DeletionPolicyDelete
	deleted := applyWarehouse(t, namespace, "deleted-warehouse", deleting)
	warehouseReady(t, retained)
	warehouseReady(t, deleted)

	// The project resource is deleted first, and waits for the warehouse and role resources that name it.
	home := client.ObjectKey{Namespace: namespace, Name: "ending-home"}
	remove[raskv1alpha1.LakehouseProject](t, home)
	conditionOf[raskv1alpha1.LakehouseProject](t, home, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonDependentsRemain)

	retainedEndsReleasedWithWhatItHolds(t, retained)
	deletedOnlyOnceEmptyAndUnprotected(t, deleted)
	gone[raskv1alpha1.LakehouseProject](t, home)
	anotherProjectsWarehouseIsLeftAsItStands(t)
}

// anotherProjectsWarehouseIsLeftAsItStands deletes, with Delete, a team's resource that names the id of a warehouse the
// estate declares in another project: the catalog refuses it the warehouse, and its deletion leaves the warehouse as
// it stands, git's, never deleted (and so never made again by the estate's converge, with another creation time).
func anotherProjectsWarehouseIsLeftAsItStands(t *testing.T) {
	t.Helper()

	before := warehouseOf(t, "lane-declared-wh")
	if before == nil || before.ManagedBy != byGit || before.Project != "lane-declared" {
		t.Fatalf("the catalog holds %+v, want lane-declared-wh the estate's, in lane-declared", before)
	}

	declareProject(t, namespace, "claiming-home", "lane-wh-claiming")

	claiming := ofProject("claiming-home", "lane-declared-wh")
	claiming.DeletionPolicy = raskv1alpha1.DeletionPolicyDelete
	claimer := applyWarehouse(t, namespace, "claimer", claiming)
	conditionOf[raskv1alpha1.LakehouseWarehouse](t, claimer, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonRefused)

	remove[raskv1alpha1.LakehouseWarehouse](t, claimer)
	gone[raskv1alpha1.LakehouseWarehouse](t, claimer)

	after := warehouseOf(t, "lane-declared-wh")
	if after == nil || after.ManagedBy != byGit || after.Project != "lane-declared" || after.CreatedAt != before.CreatedAt {
		t.Errorf("the catalog holds %+v, want lane-declared-wh as it stood: %+v", after, before)
	}
}

// retainedEndsReleasedWithWhatItHolds deletes the Retain resource of lane-wh-retained, which holds a namespace, while
// another team's resource names the same id in another project with Delete: the warehouse is released to its doors
// with its namespace, never left git's for the other team, and that team's deletion ends nothing.
func retainedEndsReleasedWithWhatItHolds(t *testing.T, retained client.ObjectKey) {
	t.Helper()

	if status := call(t, auditorToken, http.MethodPost, "/v1/namespace/lane-wh-retained$kept/create", map[string]any{}); status != http.StatusOK {
		t.Fatalf("creating a namespace in lane-wh-retained answered %d", status)
	}

	declareProject(t, neighbour, "intruding-home", "lane-wh-intruding")

	intruding := ofProject("intruding-home", "lane-wh-retained")
	intruding.DeletionPolicy = raskv1alpha1.DeletionPolicyDelete
	intruder := applyWarehouse(t, neighbour, "intruder", intruding)
	conditionOf[raskv1alpha1.LakehouseWarehouse](t, intruder, controller.ConditionConflict, metav1.ConditionTrue, controller.ReasonDeclaredElsewhere)

	remove[raskv1alpha1.LakehouseWarehouse](t, retained)
	gone[raskv1alpha1.LakehouseWarehouse](t, retained)
	stillTheTeams(t)

	remove[raskv1alpha1.LakehouseWarehouse](t, intruder)
	gone[raskv1alpha1.LakehouseWarehouse](t, intruder)
	stillTheTeams(t)
}

// stillTheTeams says lane-wh-retained stands in its project, serving, released to its doors, with its namespace.
func stillTheTeams(t *testing.T) {
	t.Helper()

	held := warehouseOf(t, "lane-wh-retained")
	if held == nil || held.ManagedBy != byDoors || held.Status != serving || held.Project != "lane-wh-ending-project" {
		t.Errorf("the catalog holds %+v, want lane-wh-retained standing in lane-wh-ending-project, serving and released to its doors", held)
	}

	if status := call(t, auditorToken, http.MethodPost, "/v1/namespace/lane-wh-retained$kept/describe", map[string]any{}); status != http.StatusOK {
		t.Errorf("describing the namespace kept in lane-wh-retained answered %d", status)
	}
}

// deletedOnlyOnceEmptyAndUnprotected deletes the Delete resource of lane-wh-deleted, protected and holding a namespace:
// the catalog refuses it until git unprotects it and its namespace is dropped, each refusal its answer to a delete that
// sends no force and no cascade, either of which would have deleted it.
func deletedOnlyOnceEmptyAndUnprotected(t *testing.T, deleted client.ObjectKey) {
	t.Helper()

	if status := call(t, auditorToken, http.MethodPost, "/v1/namespace/lane-wh-deleted$kept/create", map[string]any{}); status != http.StatusOK {
		t.Fatalf("creating a namespace in lane-wh-deleted answered %d", status)
	}

	remove[raskv1alpha1.LakehouseWarehouse](t, deleted)
	refusedAs(t, deleted, "protectedcontainererror")

	editWarehouse(t, deleted, func(spec *raskv1alpha1.LakehouseWarehouseSpec) { spec.Protected = false })
	refusedAs(t, deleted, "containerholdserror")

	if held := warehouseOf(t, "lane-wh-deleted"); held == nil || held.ManagedBy != byGit || held.Protected {
		t.Fatalf("the catalog holds %+v, want lane-wh-deleted standing, git's and unprotected", held)
	}

	if status := call(t, auditorToken, http.MethodPost, "/v1/namespace/lane-wh-deleted$kept/drop", map[string]any{}); status != http.StatusOK {
		t.Fatalf("dropping the namespace in lane-wh-deleted answered %d", status)
	}

	gone[raskv1alpha1.LakehouseWarehouse](t, deleted)

	if held := warehouseOf(t, "lane-wh-deleted"); held != nil {
		t.Errorf("the catalog still holds %+v after its resource was deleted with Delete", held)
	}
}

// refusedAs waits until the resource reports Ready false for its generation with the catalog's refusal of the problem
// type named.
func refusedAs(t *testing.T, key client.ObjectKey, problem string) {
	t.Helper()

	deadline := time.Now().Add(settle)

	var last raskv1alpha1.LakehouseWarehouse
	for time.Now().Before(deadline) {
		if err := admin.Get(t.Context(), key, &last); err != nil {
			t.Fatalf("reading %s: %v", key, err)
		}

		ready := meta.FindStatusCondition(last.Status.Conditions, controller.ConditionReady)
		if ready != nil && ready.ObservedGeneration == last.Generation && ready.Reason == controller.ReasonRefused &&
			strings.Contains(ready.Message, "/"+problem+":") {
			return
		}

		time.Sleep(time.Second)
	}

	t.Fatalf("%s never reported the catalog's %s; status: %+v", key, problem, last.Status)
}

func TestABucketAnotherWarehouseHoldsIsRefusedWithTheCatalogsReason(t *testing.T) {
	t.Parallel()
	declareProject(t, namespace, "sharing-home", "lane-wh-sharing-project")

	first := ofProject("sharing-home", "lane-wh-first")
	first.Bucket = "lane-wh-shared"
	warehouseReady(t, applyWarehouse(t, namespace, "first-on-bucket", first))

	second := ofProject("sharing-home", "lane-wh-second")
	second.Bucket = "lane-wh-shared"
	key := applyWarehouse(t, namespace, "second-on-bucket", second)

	_, ready := conditionOf[raskv1alpha1.LakehouseWarehouse](t, key, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonRefused)
	if !strings.Contains(ready.Message, "problems/") || !strings.Contains(ready.Message, "lane-wh-shared") {
		t.Errorf("Ready message %q is not the catalog's refusal naming the bucket", ready.Message)
	}

	if held := warehouseOf(t, "lane-wh-second"); held != nil {
		t.Errorf("the catalog holds %+v on a bucket another warehouse holds", held)
	}
}
