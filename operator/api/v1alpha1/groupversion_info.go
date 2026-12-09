// Package v1alpha1 holds the lakehouse's declared tenants as Kubernetes resources (ADR 0235): what a team writes in git
// and the operator makes the catalog match through the catalog's own doors.
//
// +kubebuilder:object:generate=true
// +groupName=rask.dev
package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
)

// GroupVersion is the group and version every resource of this package is served under.
var GroupVersion = schema.GroupVersion{Group: "rask.dev", Version: "v1alpha1"}

// AddToScheme adds this package's kinds to a scheme, on apimachinery alone so an importer of the API takes no
// controller dependency.
var (
	schemeBuilder = runtime.NewSchemeBuilder(addKnownTypes)
	AddToScheme   = schemeBuilder.AddToScheme
)

func addKnownTypes(scheme *runtime.Scheme) error {
	scheme.AddKnownTypes(GroupVersion, &LakehouseProject{}, &LakehouseProjectList{}, &LakehouseWarehouse{}, &LakehouseWarehouseList{},
		&LakehouseRole{}, &LakehouseRoleList{}, &LakehouseGrant{}, &LakehouseGrantList{})
	metav1.AddToGroupVersion(scheme, GroupVersion)

	return nil
}
