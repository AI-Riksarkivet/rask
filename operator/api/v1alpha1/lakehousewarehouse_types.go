package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// DeleteMode is what a drop of a table under the warehouse does.
// +kubebuilder:validation:Enum=hard;soft
type DeleteMode string

const (
	// DeleteModeHard destroys a dropped table at once.
	DeleteModeHard DeleteMode = "hard"
	// DeleteModeSoft keeps a dropped table recoverable for the profile's grace days.
	DeleteModeSoft DeleteMode = "soft"
)

// DeleteProfile is what dropping a table under the warehouse does.
// +kubebuilder:validation:XValidation:rule="self.mode == 'soft' ? has(self.graceDays) : !has(self.graceDays)",message="a soft profile names its graceDays, and a hard one names none"
type DeleteProfile struct {
	// Mode is hard, which destroys a dropped table at once, or soft, which keeps it recoverable for GraceDays.
	Mode DeleteMode `json:"mode"`

	// GraceDays is how many days a soft drop stays recoverable.
	// +optional
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=365
	GraceDays *int32 `json:"graceDays,omitempty"`
}

// ProjectReference names a LakehouseProject in the referring resource's own namespace.
type ProjectReference struct {
	// Name is the LakehouseProject resource's name.
	// +kubebuilder:validation:MinLength=1
	Name string `json:"name"`
}

// LakehouseWarehouseSpec is the desired state of a warehouse.
type LakehouseWarehouseSpec struct {
	// ProjectRef names the LakehouseProject, in this resource's namespace, whose project holds the warehouse. The
	// warehouse waits while that resource is missing or not Ready, and that resource's deletion waits for this one's.
	// Fixed once the resource exists.
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="projectRef is fixed after creation"
	ProjectRef ProjectReference `json:"projectRef"`

	// ID is the warehouse's id in the catalog, the first segment of every name beneath it, fixed once the resource
	// exists. Where the catalog refuses the id, the Ready condition carries its reason.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="id is fixed after creation"
	ID string `json:"id"`

	// Bucket is the object-store bucket that holds the warehouse's tables, fixed once the resource exists. The catalog
	// refuses a bucket another warehouse holds.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="bucket is fixed after creation"
	Bucket string `json:"bucket"`

	// Active is whether the warehouse serves. Under a deactivated one the catalog refuses every operation but a revoke.
	// +optional
	// +kubebuilder:default=true
	Active bool `json:"active"`

	// Protected is the warehouse's deletion protection.
	// +optional
	Protected bool `json:"protected,omitempty"`

	// ManagedAccess takes from the owners of the warehouse, and of what is in it, the right to grant access to it. A
	// holder of manage_grants and the project's administrators keep it.
	// +optional
	ManagedAccess bool `json:"managedAccess,omitempty"`

	// DeleteProfile is what dropping a table under the warehouse does. Absent, the catalog's default profile applies.
	// +optional
	DeleteProfile *DeleteProfile `json:"deleteProfile,omitempty"`

	// Adopt takes over a warehouse that already exists in this resource's project. Without it such a warehouse is a
	// conflict, and nothing about it changes. A warehouse of another project is always refused.
	// +optional
	Adopt bool `json:"adopt,omitempty"`

	// DeletionPolicy is what deleting the resource does to the warehouse: Retain keeps it, its tables and its bucket,
	// editable through the catalog's API; Delete asks the catalog to delete it, which it refuses for a protected or
	// non-empty warehouse, and keeps the bucket.
	// +optional
	// +kubebuilder:default=Retain
	DeletionPolicy DeletionPolicy `json:"deletionPolicy,omitempty"`
}

// LakehouseWarehouse declares a warehouse of a project in the lakehouse's catalog. While the resource exists, the
// catalog refuses a change to what it declares from anyone but the operator.
//
// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:categories=lakehouse
// +kubebuilder:metadata:annotations="helm.sh/resource-policy=keep"
// +kubebuilder:printcolumn:name="Warehouse",type=string,JSONPath=`.spec.id`
// +kubebuilder:printcolumn:name="Project",type=string,JSONPath=`.spec.projectRef.name`
// +kubebuilder:printcolumn:name="Ready",type=string,JSONPath=`.status.conditions[?(@.type=="Ready")].status`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`
type LakehouseWarehouse struct {
	metav1.TypeMeta `json:",inline"`
	// +optional
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec LakehouseWarehouseSpec `json:"spec"`
	// +optional
	Status DeclarationStatus `json:"status,omitempty"`
}

// LakehouseWarehouseList is a list of LakehouseWarehouse.
//
// +kubebuilder:object:root=true
type LakehouseWarehouseList struct {
	metav1.TypeMeta `json:",inline"`
	// +optional
	metav1.ListMeta `json:"metadata,omitempty"`

	Items []LakehouseWarehouse `json:"items"`
}

// Declared is the status the operator writes on the resource.
func (w *LakehouseWarehouse) Declared() *DeclarationStatus { return &w.Status }
