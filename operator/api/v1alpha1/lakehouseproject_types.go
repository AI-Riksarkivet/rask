package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// DeletionPolicy says what deleting the resource does to the object it declares.
// +kubebuilder:validation:Enum=Retain;Delete
type DeletionPolicy string

const (
	// DeletionPolicyRetain keeps the object and its data, and makes it editable through the catalog's API.
	DeletionPolicyRetain DeletionPolicy = "Retain"
	// DeletionPolicyDelete asks the catalog to delete the object, without force: a protected or non-empty one stays.
	DeletionPolicyDelete DeletionPolicy = "Delete"
)

// LakehouseProjectSpec is the desired state of a project.
type LakehouseProjectSpec struct {
	// ID is the project's id in the catalog, fixed once the resource exists. Where the catalog refuses the id, the
	// Ready condition carries its reason.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="id is fixed after creation"
	ID string `json:"id"`

	// Admins are the project's administrators, as the catalog names them (dex~alice). One removed from the list loses
	// the grant this resource made; an administrator granted through the catalog's API stays. The catalog refuses a
	// change that would leave the project with none.
	// +optional
	// +listType=set
	// +kubebuilder:validation:items:Pattern=`^[a-z0-9-]+~.+$`
	Admins []string `json:"admins,omitempty"`

	// Protected is the project's deletion protection.
	// +optional
	Protected bool `json:"protected,omitempty"`

	// Adopt takes over a project that already exists in the catalog. Without it such a project is a conflict, and
	// nothing about it changes.
	// +optional
	Adopt bool `json:"adopt,omitempty"`

	// DeletionPolicy is what deleting the resource does to the project: Retain keeps it and its data, editable through
	// the catalog's API; Delete asks the catalog to delete it, which it refuses for a protected or non-empty project.
	// +optional
	// +kubebuilder:default=Retain
	DeletionPolicy DeletionPolicy `json:"deletionPolicy,omitempty"`
}

// LakehouseProject declares a project in the lakehouse's catalog. While the resource exists, the catalog refuses a
// change to what it declares from anyone but the operator.
//
// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:categories=lakehouse
// +kubebuilder:metadata:annotations="helm.sh/resource-policy=keep"
// +kubebuilder:printcolumn:name="Project",type=string,JSONPath=`.spec.id`
// +kubebuilder:printcolumn:name="Ready",type=string,JSONPath=`.status.conditions[?(@.type=="Ready")].status`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`
type LakehouseProject struct {
	metav1.TypeMeta `json:",inline"`
	// +optional
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec LakehouseProjectSpec `json:"spec"`
	// +optional
	Status DeclarationStatus `json:"status,omitempty"`
}

// LakehouseProjectList is a list of LakehouseProject.
//
// +kubebuilder:object:root=true
type LakehouseProjectList struct {
	metav1.TypeMeta `json:",inline"`
	// +optional
	metav1.ListMeta `json:"metadata,omitempty"`

	Items []LakehouseProject `json:"items"`
}

// Declared is the status the operator writes on the resource.
func (p *LakehouseProject) Declared() *DeclarationStatus { return &p.Status }
