package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// DeclarationStatus is what the catalog last answered about the declared object.
type DeclarationStatus struct {
	// ObservedGeneration is the generation of the spec the conditions describe.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`

	// Conditions are keyed by type: `Ready` says whether the catalog holds the object as declared, `Conflict` why the
	// resource changes nothing, `Drifted` the last difference the operator found and corrected, `Waiting` that something
	// the resource names is missing or not Ready, and `CatalogAnswered` whether the catalog answered when it was last
	// asked. While `CatalogAnswered` is False, a True `Ready` says what the catalog last answered.
	// +optional
	// +listType=map
	// +listMapKey=type
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}
