package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// DeclarationStatus holds only what the catalog's doors answered about the object a resource declares.
type DeclarationStatus struct {
	// ObservedGeneration is the generation of the spec the conditions describe.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`

	// Conditions are keyed by type: `Ready` says whether the catalog holds the object as declared, `Conflict` why the
	// resource changes nothing, `Drifted` the last difference found behind the declaration and corrected, and, on a
	// resource that names a project, `Waiting` while that project's resource is missing or not Ready.
	// +optional
	// +listType=map
	// +listMapKey=type
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}
