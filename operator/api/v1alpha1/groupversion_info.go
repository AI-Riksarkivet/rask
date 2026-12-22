// Package v1alpha1 defines the resources a team declares its projects, warehouses, roles and grants with.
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

var (
	schemeBuilder = runtime.NewSchemeBuilder(addKnownTypes)
	// AddToScheme adds this package's kinds to a scheme.
	AddToScheme = schemeBuilder.AddToScheme
)

func addKnownTypes(scheme *runtime.Scheme) error {
	scheme.AddKnownTypes(GroupVersion, &LakehouseProject{}, &LakehouseProjectList{}, &LakehouseWarehouse{}, &LakehouseWarehouseList{},
		&LakehouseRole{}, &LakehouseRoleList{}, &LakehouseGrant{}, &LakehouseGrantList{})
	metav1.AddToGroupVersion(scheme, GroupVersion)

	return nil
}
