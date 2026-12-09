package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// LakehouseRoleSpec is what git declares of a project's role: its name, what it is for, and exactly who is in it.
type LakehouseRoleSpec struct {
	// ProjectRef names the LakehouseProject, in this resource's namespace, whose project holds the role. While that
	// resource is missing or not Ready the role waits, and it is not deleted while this resource names it. It is fixed
	// once the resource exists, so an edit cannot move the declaration to another project.
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="projectRef is fixed after creation"
	ProjectRef ProjectReference `json:"projectRef"`

	// Name is the role's name, unique in its project. It is fixed once the resource exists: the catalog renames no role,
	// so another name is another role.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="name is fixed after creation"
	Name string `json:"name"`

	// Description says what the role is for.
	// +optional
	// +kubebuilder:validation:MaxLength=1024
	Description *string `json:"description,omitempty"`

	// Members are the principals in the role, as the catalog names them (dex~alice, or a machine identity such as
	// kubernetes~system:serviceaccount:<namespace>:<name>). The role holds exactly these: anyone else found in it was
	// put there behind the declaration and is taken out.
	// +optional
	// +listType=set
	// +kubebuilder:validation:items:Pattern=`^[a-z0-9-]+~.+$`
	Members []string `json:"members,omitempty"`

	// Adopt takes a role of the name that already stands in the project and git does not declare. Without it such a
	// role is a conflict, and nothing about it changes.
	// +optional
	Adopt bool `json:"adopt,omitempty"`

	// DeletionPolicy is what deleting the resource does to the role: Retain keeps it, its members and every grant made
	// to it, and releases it to its project's role doors; Delete ends it as the role door does, revoking what it holds,
	// which the catalog refuses while ending it would leave its project with no administrator.
	// +optional
	// +kubebuilder:default=Retain
	DeletionPolicy DeletionPolicy `json:"deletionPolicy,omitempty"`
}

// LakehouseRoleStatus is what the operator found of the role.
type LakehouseRoleStatus struct {
	DeclarationStatus `json:",inline"`

	// ID is the role's id in the catalog, which its grants name (role:<id>#assignee), as the catalog last answered it.
	// The resource's deletion finds its role by it, and ends it only where the catalog answers that id as the declared
	// role, git's, of this name in this resource's project.
	// +optional
	ID string `json:"id,omitempty"`
}

// LakehouseRole declares a role of a declared project in the lakehouse's catalog, and its members, marked as managed
// by git.
//
// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:categories=lakehouse
// +kubebuilder:metadata:annotations="helm.sh/resource-policy=keep"
// +kubebuilder:printcolumn:name="Role",type=string,JSONPath=`.spec.name`
// +kubebuilder:printcolumn:name="Project",type=string,JSONPath=`.spec.projectRef.name`
// +kubebuilder:printcolumn:name="Ready",type=string,JSONPath=`.status.conditions[?(@.type=="Ready")].status`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`
type LakehouseRole struct {
	metav1.TypeMeta `json:",inline"`
	// +optional
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec LakehouseRoleSpec `json:"spec"`
	// +optional
	Status LakehouseRoleStatus `json:"status,omitempty"`
}

// LakehouseRoleList is a list of LakehouseRole.
//
// +kubebuilder:object:root=true
type LakehouseRoleList struct {
	metav1.TypeMeta `json:",inline"`
	// +optional
	metav1.ListMeta `json:"metadata,omitempty"`

	Items []LakehouseRole `json:"items"`
}

// Declared is the status the operator writes on the resource.
func (r *LakehouseRole) Declared() *DeclarationStatus { return &r.Status.DeclarationStatus }
