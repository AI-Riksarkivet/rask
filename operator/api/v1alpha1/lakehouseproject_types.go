package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// LakehouseProjectSpec is what git declares of a project.
type LakehouseProjectSpec struct {
	// ID is the project's id in the catalog. It is fixed once the resource exists, so an edit cannot point the
	// declaration at another project. Its form is the catalog's to judge: a name the catalog refuses is shown on the
	// resource with the catalog's reason, rather than refused here by a second copy of the catalog's rule.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="id is fixed after creation"
	ID string `json:"id"`
}

// LakehouseProjectStatus holds only what the catalog's doors answered.
type LakehouseProjectStatus struct {
	// ObservedGeneration is the generation of the spec the conditions describe.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`

	// Conditions are keyed by type: `Ready` says whether the catalog holds the project as declared.
	// +optional
	// +listType=map
	// +listMapKey=type
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

// LakehouseProject declares a project in the lakehouse's catalog, marked as managed by git.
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
	Status LakehouseProjectStatus `json:"status,omitempty"`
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
