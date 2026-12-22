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
	"k8s.io/client-go/util/retry"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	raskv1alpha1 "rask.dev/operator/api/v1alpha1"
	"rask.dev/operator/internal/controller"
)

// warehouse is the catalog's record of a warehouse.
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

// warehouseOf is the catalog's record of warehouse id, or nil where it holds none, which the read door answers with 403.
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

func applyWarehouse(t *testing.T, ns, name string, spec raskv1alpha1.LakehouseWarehouseSpec) client.ObjectKey {
	t.Helper()

	resource := &raskv1alpha1.LakehouseWarehouse{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}, Spec: spec}
	if err := admin.Create(t.Context(), resource); err != nil {
		t.Fatalf("applying %s/%s: %v", ns, name, err)
	}

	return client.ObjectKeyFromObject(resource)
}

func editWarehouse(t *testing.T, key client.ObjectKey, change func(*raskv1alpha1.LakehouseWarehouseSpec)) {
	t.Helper()

	if err := tryEditWarehouse(t, key, change); err != nil {
		t.Fatalf("editing %s: %v", key, err)
	}
}

// tryEditWarehouse is editWarehouse answering the API server's refusal of the edit.
func tryEditWarehouse(t *testing.T, key client.ObjectKey, change func(*raskv1alpha1.LakehouseWarehouseSpec)) error {
	t.Helper()

	// The operator writes the resource's status meanwhile, which refuses an edit of the copy read before.
	return retry.RetryOnConflict(retry.DefaultBackoff, func() error {
		var resource raskv1alpha1.LakehouseWarehouse
		if err := admin.Get(t.Context(), key, &resource); err != nil {
			return err
		}

		change(&resource.Spec)

		return admin.Update(t.Context(), &resource)
	})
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

// maintained is what the catalog's describe answers of a project's maintenance policy.
type maintained struct {
	Set            bool `json:"set"`
	RetentionDays  *int `json:"retention_days"`
	RetainVersions *int `json:"retain_versions"`
	CleanupEnabled bool `json:"cleanup_enabled"`
	CompactEnabled bool `json:"compact_enabled"`
}

// governedBy is the project's maintenance policy and whether the warehouse has managed access, as the estate admin
// reads them.
func governedBy(t *testing.T, project, warehouse string) (maintained, bool) {
	t.Helper()

	var (
		policy maintained
		access struct {
			ManagedAccess bool `json:"managed_access"`
		}
	)

	for path, into := range map[string]any{
		"/management/v1/project/" + project + "/policy/describe":             &policy,
		"/management/v1/warehouse/" + warehouse + "/managed-access/describe": &access,
	} {
		if status := ask(t, auditorToken, http.MethodPost, path, nil, into); status != http.StatusOK {
			t.Fatalf("POST %s answered %d", path, status)
		}
	}

	return policy, access.ManagedAccess
}

func TestManagedAccessAndAProjectsMaintenancePolicyAreGitsToSetAndToTakeAway(t *testing.T) {
	t.Parallel()

	const id = "lane-wh-governed"

	home := apply(t, namespace, "governed-home", raskv1alpha1.LakehouseProjectSpec{
		ID: id, Admins: []string{alice, bob},
		MaintenancePolicy: &raskv1alpha1.MaintenancePolicy{RetentionDays: ptr.To[int32](30), CompactEnabled: true, OptimizeIndicesEnabled: true},
	})
	conditionOf[raskv1alpha1.LakehouseProject](t, home, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	// Ready means governed: the project holds its policy before a warehouse stands in it.
	var policy maintained
	if status := ask(t, auditorToken, http.MethodPost, "/management/v1/project/"+id+"/policy/describe", nil, &policy); status != http.StatusOK || !policy.Set {
		t.Fatalf("the Ready project's policy reads %d %+v, want the declared one", status, policy)
	}

	spec := ofProject("governed-home", id)
	spec.ManagedAccess = true
	key := applyWarehouse(t, namespace, "governed", spec)
	warehouseReady(t, key)

	declared := func(policy maintained, managed bool) bool {
		return managed && policy.Set && policy.RetentionDays != nil && *policy.RetentionDays == 30 && policy.RetainVersions == nil &&
			!policy.CleanupEnabled && policy.CompactEnabled
	}
	if policy, managed := governedBy(t, id, id); !declared(policy, managed) {
		t.Fatalf("the catalog holds policy %+v and managed access %t, want both as declared", policy, managed)
	}

	changedBehindGit(t, id)

	if note := driftRecorded(t, home); !strings.Contains(note, "retainVersions 1") {
		t.Errorf("the project's drift recorded %q, which does not name the policy found", note)
	}

	if note := driftRecorded(t, key); !strings.Contains(note, "managed access: false") {
		t.Errorf("the warehouse's drift recorded %q, which does not name managed access", note)
	}

	governedAs(t, id, "both as declared again", declared)

	edit(t, home, func(spec *raskv1alpha1.LakehouseProjectSpec) { spec.MaintenancePolicy = nil })
	editWarehouse(t, key, func(spec *raskv1alpha1.LakehouseWarehouseSpec) { spec.ManagedAccess = false })
	governedAs(t, id, "neither", func(policy maintained, managed bool) bool { return !policy.Set && !managed })
}

// changedBehindGit has an administrator of the project refused a change to the policy and the managed access of id, and
// then makes it as the operator's own identity, which alone can change them behind the declaration.
func changedBehindGit(t *testing.T, id string) {
	t.Helper()

	changes := map[string]any{
		"/management/v1/project/" + id + "/policy/set":           map[string]any{"retain_versions": 1, "cleanup_enabled": true},
		"/management/v1/warehouse/" + id + "/managed-access/set": map[string]any{"enabled": false},
	}
	for path, body := range changes {
		var problem struct {
			Detail string `json:"detail"`
		}
		if status := ask(t, memberToken, http.MethodPost, path, body, &problem); status != http.StatusForbidden || !strings.Contains(problem.Detail, "git") {
			t.Errorf("%s's POST %s answered %d %q, want git's refusal", bob, path, status, problem.Detail)
		}

		if status := call(t, catalogToken, http.MethodPost, path, body); status != http.StatusOK {
			t.Fatalf("POST %s as the operator answered %d", path, status)
		}
	}
}

// governedAs waits until the project and the warehouse id are governed as is says.
func governedAs(t *testing.T, id, want string, is func(maintained, bool) bool) {
	t.Helper()

	var (
		policy  maintained
		managed bool
	)

	for deadline := time.Now().Add(settle); time.Now().Before(deadline); time.Sleep(time.Second) {
		if policy, managed = governedBy(t, id, id); is(policy, managed) {
			return
		}
	}

	t.Fatalf("the catalog holds policy %+v and managed access %t, want %s", policy, managed, want)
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

	// A change git did not make, with the operator's own token, since the catalog refuses it from anyone else.
	if status := call(t, catalogToken, http.MethodPost, "/management/v1/warehouses/lane-wh-changing/activate", nil); status != http.StatusOK {
		t.Fatalf("activating lane-wh-changing behind its declaration answered %d", status)
	}

	activationCorrected(t, key, "lane-wh-changing")
}

// activationCorrected waits until the operator has reported the activation of warehouse id as drift and deactivated it.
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

// deletedOnlyOnceEmptyAndUnprotected deletes the Delete resource of lane-wh-deleted, protected and holding a namespace.
// The catalog refuses it until it is unprotected and empty, which shows the operator sends neither force nor cascade.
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
