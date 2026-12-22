package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// LakehouseRoleSpec is the desired state of a project's role.
type LakehouseRoleSpec struct {
	// ProjectRef names the LakehouseProject, in this resource's namespace, whose project holds the role. The role waits
	// while that resource is missing or not Ready, and that resource's deletion waits for this one's. Fixed once the
	// resource exists.
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="projectRef is fixed after creation"
	ProjectRef ProjectReference `json:"projectRef"`

	// Name is the role's name, unique in its project and fixed once the resource exists.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="name is fixed after creation"
	Name string `json:"name"`

	// Description says what the role is for.
	// +optional
	// +kubebuilder:validation:MaxLength=1024
	Description *string `json:"description,omitempty"`

	// Members are the principals in the role, as the catalog names them (dex~alice, or a machine identity such as
	// kubernetes~system:serviceaccount:<namespace>:<name>). The role holds exactly these: anyone else found in it is
	// taken out.
	// +optional
	// +listType=set
	// +kubebuilder:validation:items:Pattern=`^[a-z0-9-]+~.+$`
	Members []string `json:"members,omitempty"`

	// Adopt takes over a role of the name that already exists in the project. Without it such a role is a conflict, and
	// nothing about it changes.
	// +optional
	Adopt bool `json:"adopt,omitempty"`

	// DeletionPolicy is what deleting the resource does to the role: Retain keeps it, its members and its grants,
	// editable through the catalog's API; Delete ends it and revokes its grants, which the catalog refuses where that
	// would leave the project with no administrator.
	// +optional
	// +kubebuilder:default=Retain
	DeletionPolicy DeletionPolicy `json:"deletionPolicy,omitempty"`
}

// LakehouseRoleStatus is the observed state of the role.
type LakehouseRoleStatus struct {
	DeclarationStatus `json:",inline"`

	// ID is the role's id in the catalog, which its grants name (role:<id>#assignee).
	// +optional
	ID string `json:"id,omitempty"`
}

// LakehouseRole declares a role of a project in the lakehouse's catalog, and its members. While the resource exists,
// the catalog refuses a change to what it declares from anyone but the operator.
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
