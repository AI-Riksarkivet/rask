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

// MaintenancePolicy is how maintenance treats the tables of a project that no table or namespace policy governs. A
// field left out takes the estate's default.
type MaintenancePolicy struct {
	// RetentionDays is how many days an old table version is kept. A tagged version is kept past it.
	// +optional
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=3650
	RetentionDays *int32 `json:"retentionDays,omitempty"`

	// RetainVersions is how many of a table's newest versions are kept.
	// +optional
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=100000
	RetainVersions *int32 `json:"retainVersions,omitempty"`

	// CleanupEnabled is whether old versions are removed at all; false keeps every version.
	// +optional
	// +kubebuilder:default=true
	CleanupEnabled bool `json:"cleanupEnabled"`

	// CompactEnabled is whether a table that needs a compaction is reported as due for one.
	// +optional
	// +kubebuilder:default=true
	CompactEnabled bool `json:"compactEnabled"`

	// OptimizeIndicesEnabled is whether a table whose indices need an update is reported as due for one.
	// +optional
	// +kubebuilder:default=true
	OptimizeIndicesEnabled bool `json:"optimizeIndicesEnabled"`

	// CompactIntervalHours is the least time between two maintenance passes of a table.
	// +optional
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=8760
	CompactIntervalHours *int32 `json:"compactIntervalHours,omitempty"`

	// TargetRowsPerFragment is the fragment size a compaction aims at.
	// +optional
	// +kubebuilder:validation:Minimum=1024
	// +kubebuilder:validation:Maximum=10000000
	TargetRowsPerFragment *int32 `json:"targetRowsPerFragment,omitempty"`
}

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

	// MaintenancePolicy is the project's maintenance policy, set before the project is Ready, so no table is made in it
	// ungoverned. Absent, the project has no policy of its own, and one set earlier is removed.
	// +optional
	MaintenancePolicy *MaintenancePolicy `json:"maintenancePolicy,omitempty"`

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
