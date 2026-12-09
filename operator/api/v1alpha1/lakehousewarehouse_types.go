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

// DeleteProfile is what a drop under the warehouse does.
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

// ProjectReference names the LakehouseProject resource, in the referrer's own Kubernetes namespace, that declares the
// project an object belongs to. It has no namespace field: a team attaches objects only to a project declared in its
// own namespace.
type ProjectReference struct {
	// Name is the LakehouseProject resource's name.
	// +kubebuilder:validation:MinLength=1
	Name string `json:"name"`
}

// LakehouseWarehouseSpec is what git declares of a warehouse.
type LakehouseWarehouseSpec struct {
	// ProjectRef names the LakehouseProject, in this resource's namespace, whose project holds the warehouse. While
	// that resource is missing or not Ready the warehouse waits, and it is not deleted while this resource names it. It
	// is fixed once the resource exists, so an edit cannot move the declaration to another project.
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="projectRef is fixed after creation"
	ProjectRef ProjectReference `json:"projectRef"`

	// ID is the warehouse's id in the catalog, the first segment of every name beneath it. It is fixed once the resource
	// exists. Its form is the catalog's to judge, and a refusal is shown on the resource with the catalog's reason.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="id is fixed after creation"
	ID string `json:"id"`

	// Bucket is the object-store bucket that holds the warehouse's tables. A bucket backs one warehouse; one another
	// warehouse holds is refused by the catalog. It is fixed once the resource exists, since a warehouse keeps its bucket.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="bucket is fixed after creation"
	Bucket string `json:"bucket"`

	// Active is whether the warehouse serves: a deactivated warehouse refuses every operation beneath it.
	// +optional
	// +kubebuilder:default=true
	Active bool `json:"active"`

	// Protected is the warehouse's deletion protection.
	// +optional
	Protected bool `json:"protected,omitempty"`

	// DeleteProfile is what a drop under the warehouse does. Absent, a drop takes the estate's own grace period.
	// +optional
	DeleteProfile *DeleteProfile `json:"deleteProfile,omitempty"`

	// Adopt takes a warehouse that already stands in the catalog, in this resource's project, and git does not
	// declare. Without it such a warehouse is a conflict, and nothing about it changes; a warehouse of another project
	// is refused whatever Adopt says.
	// +optional
	Adopt bool `json:"adopt,omitempty"`

	// DeletionPolicy is what deleting the resource does to the warehouse: Retain keeps it, its tables and its bucket and
	// releases it to its doors; Delete asks the catalog to delete it, which a protected or non-empty warehouse refuses,
	// and never empties its bucket.
	// +optional
	// +kubebuilder:default=Retain
	DeletionPolicy DeletionPolicy `json:"deletionPolicy,omitempty"`
}

// LakehouseWarehouse declares a warehouse of a declared project in the lakehouse's catalog, marked as managed by git.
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
