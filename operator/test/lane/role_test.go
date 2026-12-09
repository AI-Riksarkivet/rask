//go:build lane

package lane

import (
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/catalog"
	"github.com/AI-Riksarkivet/rask/operator/internal/controller"
)

// pipeline is a machine identity, whose principal carries colons the catalog stores percent-encoded.
const pipeline = "kubernetes~system:serviceaccount:lane:pipeline"

// carol is a principal nobody declares, put in a role behind the declaration.
const carol = "dex~carol"

// role is the catalog's read of a role, as the lane's estate admin reads it.
type role struct {
	ID          string   `json:"id"`
	Name        string   `json:"name"`
	Project     string   `json:"project"`
	Description *string  `json:"description"`
	ManagedBy   string   `json:"managed_by"`
	Assignees   []string `json:"assignees"`
}

// roleOf is the catalog's record of role id of project as the estate admin reads it, or nil where it holds none.
func roleOf(t *testing.T, project, id string) *role {
	t.Helper()

	var record role

	switch status := catalogGet(t, "/management/v1/projects/"+project+"/roles/"+id, &record); status {
	case http.StatusOK:
		slices.Sort(record.Assignees)

		return &record
	case http.StatusNotFound:
		return nil
	default:
		t.Fatalf("reading role %s of project %s answered %d", id, project, status)

		return nil
	}
}

// applyRole creates a LakehouseRole of spec in ns and returns its key.
func applyRole(t *testing.T, ns, name string, spec raskv1alpha1.LakehouseRoleSpec) client.ObjectKey {
	t.Helper()

	resource := &raskv1alpha1.LakehouseRole{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}, Spec: spec}
	if err := admin.Create(t.Context(), resource); err != nil {
		t.Fatalf("applying %s/%s: %v", ns, name, err)
	}

	return client.ObjectKeyFromObject(resource)
}

// editRole changes a role resource's spec as a team's next commit does.
func editRole(t *testing.T, key client.ObjectKey, change func(*raskv1alpha1.LakehouseRoleSpec)) {
	t.Helper()

	var resource raskv1alpha1.LakehouseRole
	if err := admin.Get(t.Context(), key, &resource); err != nil {
		t.Fatal(err)
	}

	change(&resource.Spec)

	if err := admin.Update(t.Context(), &resource); err != nil {
		t.Fatalf("editing %s: %v", key, err)
	}
}

// roleReady waits until the role resource reports Ready for its generation, and is the role id it reports.
func roleReady(t *testing.T, key client.ObjectKey) string {
	t.Helper()

	resource, _ := conditionOf[raskv1alpha1.LakehouseRole](t, key, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)

	return resource.Status.ID
}

// inProject is a role resource's spec of the role name in the project resource named project.
func inProject(project, name string, members ...string) raskv1alpha1.LakehouseRoleSpec {
	return raskv1alpha1.LakehouseRoleSpec{ProjectRef: raskv1alpha1.ProjectReference{Name: project}, Name: name, Members: members}
}

// holds waits until the catalog holds role id of project as git's with exactly the principals named in it.
func holds(t *testing.T, project, id string, principals ...string) {
	t.Helper()

	want := make([]string, 0, len(principals))
	for _, p := range principals {
		want = append(want, catalog.UserOf(p))
	}

	slices.Sort(want)

	deadline := time.Now().Add(settle)

	var held *role
	for time.Now().Before(deadline) {
		if held = roleOf(t, project, id); held != nil && held.ManagedBy == byGit && slices.Equal(held.Assignees, want) {
			return
		}

		time.Sleep(time.Second)
	}

	t.Fatalf("the catalog holds %+v, want role %s of %s git's with %v", held, id, project, want)
}

// assignBehind puts user in role id through the estate admin's raw tuple door, which no declaration lock refuses: a
// change made behind the declaration.
func assignBehind(t *testing.T, user, relation, object string) {
	t.Helper()

	tuple := map[string]string{"user": user, relationKey: relation, "object": object}
	if status := call(t, auditorToken, http.MethodPost, "/management/v1/access/tuples", tuple); status != http.StatusOK {
		t.Fatalf("writing %v at the raw tuple door answered %d", tuple, status)
	}
}

// relationKey names the rung in a door's body and in a grant event.
const relationKey = "relation"

// tuple is one relationship as the raw tuple door answers it.
type tuple struct {
	User     string `json:"user"`
	Relation string `json:"relation"`
	Object   string `json:"object,omitempty"`
}

// tuplesOn are the relationships the catalog holds on object, as the estate admin's tuple listing answers them.
func tuplesOn(t *testing.T, object string) []tuple {
	t.Helper()

	var page struct {
		Tuples []tuple `json:"tuples"`
	}
	if status := catalogGet(t, "/management/v1/access/tuples?object="+object, &page); status != http.StatusOK {
		t.Fatalf("listing the tuples on %s answered %d", object, status)
	}

	return page.Tuples
}

func TestADeclaredRoleIsMadeWithItsMembersAndReady(t *testing.T) {
	t.Parallel()
	declareProject(t, namespace, "role-made-home", "lane-role-made")

	spec := inProject("role-made-home", "stewards", bob, pipeline)
	spec.Description = new("keeps the tables")
	key := applyRole(t, namespace, "stewards", spec)
	id := roleReady(t, key)

	held := roleOf(t, "lane-role-made", id)
	want := []string{catalog.UserOf(bob), catalog.UserOf(pipeline)}
	slices.Sort(want)

	if held == nil || held.Name != "stewards" || held.ManagedBy != byGit || held.Description == nil ||
		*held.Description != "keeps the tables" || !slices.Equal(held.Assignees, want) {
		t.Fatalf("the catalog holds %+v, want stewards git's, described, with %v", held, want)
	}

	// Rechecked several times over, a role holding exactly its members is found as declared each time: the machine
	// member is read back under the catalog's spelling of it.
	for deadline := time.Now().Add(15 * time.Second); time.Now().Before(deadline); time.Sleep(time.Second) {
		if note, found := driftNoted(t, key); found {
			t.Fatalf("a role holding exactly its members was reported drifted: %s", note)
		}
	}
}

func TestAMemberChangeInTheResourceOrBehindItIsMadeOrCorrected(t *testing.T) {
	t.Parallel()
	declareProject(t, namespace, "role-moving-home", "lane-role-moving")

	key := applyRole(t, namespace, "readers", inProject("role-moving-home", "readers", bob))
	id := roleReady(t, key)
	holds(t, "lane-role-moving", id, bob)

	editRole(t, key, func(spec *raskv1alpha1.LakehouseRoleSpec) { spec.Members = []string{pipeline} })
	holds(t, "lane-role-moving", id, pipeline)

	assignBehind(t, catalog.UserOf(carol), "assignee", "role:"+id)

	_, drifted := conditionOf[raskv1alpha1.LakehouseRole](t, key, controller.ConditionDrifted, metav1.ConditionFalse, controller.ReasonCorrected)
	if !strings.Contains(drifted.Message, catalog.UserOf(carol)) {
		t.Errorf("Drifted says %q, which does not name %s", drifted.Message, carol)
	}

	if note, found := driftNoted(t, key); !found || !strings.Contains(note, catalog.UserOf(carol)) {
		t.Errorf("the Drifted event says %q, want it naming %s", note, carol)
	}

	holds(t, "lane-role-moving", id, pipeline)
}

func TestARoleChangeThatWouldLeaveTheProjectWithNoAdministratorIsRefusedAndShown(t *testing.T) {
	t.Parallel()
	// The project declares no administrator of its own, so the role below is what administers it; alice is only a
	// member, who reads its roles.
	home := apply(t, namespace, "role-admin-home", raskv1alpha1.LakehouseProjectSpec{ID: "lane-role-admin"})
	conditionOf[raskv1alpha1.LakehouseProject](t, home, controller.ConditionReady, metav1.ConditionTrue, controller.ReasonDeclared)
	assignBehind(t, catalog.UserOf(alice), "member", "project:lane-role-admin")

	key := applyRole(t, namespace, "administrators", inProject("role-admin-home", "administrators", bob))
	id := roleReady(t, key)
	assignBehind(t, "role:"+id+"#assignee", "admin", "project:lane-role-admin")

	editRole(t, key, func(spec *raskv1alpha1.LakehouseRoleSpec) { spec.Members = nil })

	_, ready := conditionOf[raskv1alpha1.LakehouseRole](t, key, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonRefused)
	if !strings.Contains(ready.Message, "concurrentmodificationerror") {
		t.Errorf("Ready says %q, want the catalog's refusal to leave the project with no administrator", ready.Message)
	}

	holds(t, "lane-role-admin", id, bob)
}

func TestAnExistingRoleIsTakenOnlyWhenTheResourceAdoptsIt(t *testing.T) {
	t.Parallel()
	declareProject(t, namespace, "role-adopt-home", "lane-role-adopt")

	if status := call(t, auditorToken, http.MethodPost, "/management/v1/projects/lane-role-adopt/roles", map[string]string{"name": "found"}); status != http.StatusCreated {
		t.Fatalf("making role found at its door answered %d", status)
	}

	key := applyRole(t, namespace, "found", inProject("role-adopt-home", "found", bob))
	conditionOf[raskv1alpha1.LakehouseRole](t, key, controller.ConditionConflict, metav1.ConditionTrue, controller.ReasonNotDeclaredByGit)

	editRole(t, key, func(spec *raskv1alpha1.LakehouseRoleSpec) { spec.Adopt = true })
	id := roleReady(t, key)
	holds(t, "lane-role-adopt", id, bob)
}

func TestDeletingARoleResourceRetainsOrEndsItsRole(t *testing.T) {
	t.Parallel()
	declareProject(t, namespace, "role-ending-home", "lane-role-ending")

	retained := applyRole(t, namespace, "kept", inProject("role-ending-home", "kept", bob))
	ending := inProject("role-ending-home", "ended", bob)
	ending.DeletionPolicy = raskv1alpha1.DeletionPolicyDelete
	ended := applyRole(t, namespace, "ended", ending)
	keptID, endedID := roleReady(t, retained), roleReady(t, ended)
	grant := tuple{User: "role:" + keptID + "#assignee", Relation: "member", Object: "project:lane-role-ending"}
	assignBehind(t, grant.User, grant.Relation, grant.Object)

	// The project resource is deleted first, and waits for the role resources that name it.
	home := client.ObjectKey{Namespace: namespace, Name: "role-ending-home"}
	remove[raskv1alpha1.LakehouseProject](t, home)
	conditionOf[raskv1alpha1.LakehouseProject](t, home, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonDependentsRemain)

	remove[raskv1alpha1.LakehouseRole](t, retained)
	gone[raskv1alpha1.LakehouseRole](t, retained)

	if held := roleOf(t, "lane-role-ending", keptID); held == nil || held.ManagedBy != byDoors ||
		!slices.Equal(held.Assignees, []string{catalog.UserOf(bob)}) {
		t.Errorf("the catalog holds %+v, want kept released to its doors with %s in it", held, bob)
	}

	if !slices.Contains(tuplesOn(t, grant.Object), grant) {
		t.Errorf("the grant %+v to the retained role is gone", grant)
	}

	remove[raskv1alpha1.LakehouseRole](t, ended)
	gone[raskv1alpha1.LakehouseRole](t, ended)

	if held := roleOf(t, "lane-role-ending", endedID); held != nil {
		t.Errorf("the catalog still holds %+v after its resource was deleted with Delete", held)
	}

	gone[raskv1alpha1.LakehouseProject](t, home)
}
