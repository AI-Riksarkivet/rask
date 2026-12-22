package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// WarehouseReference names a LakehouseWarehouse in the referring resource's own namespace.
type WarehouseReference struct {
	// Name is the LakehouseWarehouse resource's name.
	// +kubebuilder:validation:MinLength=1
	Name string `json:"name"`
}

// RoleReference names a LakehouseRole in the referring resource's own namespace.
type RoleReference struct {
	// Name is the LakehouseRole resource's name.
	// +kubebuilder:validation:MinLength=1
	Name string `json:"name"`
}

// NamespaceTarget is a namespace of a declared warehouse, by its path beneath the warehouse.
type NamespaceTarget struct {
	// WarehouseRef names the LakehouseWarehouse, in this resource's namespace, whose warehouse holds the namespace.
	WarehouseRef WarehouseReference `json:"warehouseRef"`

	// Path is the namespace's name beneath its warehouse, one segment per level (["raw", "audio"]).
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:items:MinLength=1
	// +kubebuilder:validation:items:Pattern=`^[^$]+$`
	Path []string `json:"path"`
}

// GrantTarget is the object a grant is made on: exactly one of a project, a warehouse or a namespace, through a
// resource in this resource's namespace.
// +kubebuilder:validation:XValidation:rule="[has(self.projectRef), has(self.warehouseRef), has(self.__namespace__)].filter(x, x).size() == 1",message="a target is exactly one of projectRef, warehouseRef and namespace"
type GrantTarget struct {
	// ProjectRef names the LakehouseProject whose project the grant is made on.
	// +optional
	ProjectRef *ProjectReference `json:"projectRef,omitempty"`

	// WarehouseRef names the LakehouseWarehouse whose warehouse the grant is made on.
	// +optional
	WarehouseRef *WarehouseReference `json:"warehouseRef,omitempty"`

	// Namespace is the namespace the grant is made on.
	// +optional
	Namespace *NamespaceTarget `json:"namespace,omitempty"`
}

// LakehouseGrantSpec is one relation on a project, a warehouse or a namespace, to one principal or to the members of
// one declared role.
// +kubebuilder:validation:XValidation:rule="has(self.principal) != has(self.roleRef)",message="a grant names exactly one of principal and roleRef"
// +kubebuilder:validation:XValidation:rule="!has(self.target.projectRef) || self.relation != 'admin'",message="a project's administrators are its LakehouseProject's admins"
type LakehouseGrantSpec struct {
	// Target is the object the grant is made on.
	Target GrantTarget `json:"target"`

	// Relation is the relation granted (reader, writer, describer, decider, ...), as the catalog's authorization model
	// names it for the target's kind. Where the catalog refuses it, the Ready condition carries the reason.
	// +kubebuilder:validation:Pattern=`^[a-z_]+$`
	// +kubebuilder:validation:MaxLength=64
	Relation string `json:"relation"`

	// Principal is who is granted the relation, as the catalog names them (dex~alice, or a machine identity such as
	// kubernetes~system:serviceaccount:<namespace>:<name>).
	// +optional
	// +kubebuilder:validation:Pattern=`^[a-z0-9-]+~.+$`
	Principal string `json:"principal,omitempty"`

	// RoleRef names a LakehouseRole in this resource's namespace whose members are granted the relation. The grant
	// waits until that role resource is Ready.
	// +optional
	RoleRef *RoleReference `json:"roleRef,omitempty"`
}

// GrantedObject is the grant as the operator last made it, which the resource's deletion revokes.
type GrantedObject struct {
	// Kind is the target's kind: project, warehouse or namespace.
	Kind string `json:"kind"`
	// ID is the target's id in the catalog (a namespace's is its warehouse and path joined by $).
	ID string `json:"id"`
	// User is the subject granted (user:dex~alice, role:<id>#assignee).
	User string `json:"user"`
	// Object is the target in the authorization model (project:acme, namespace:<uuid>).
	// +optional
	Object string `json:"object,omitempty"`
}

// LakehouseGrantStatus is the observed state of the grant.
type LakehouseGrantStatus struct {
	DeclarationStatus `json:",inline"`

	// Granted is the grant the operator last made for this resource.
	// +optional
	Granted *GrantedObject `json:"granted,omitempty"`
}

// LakehouseGrant declares one grant on a project, warehouse or namespace of the lakehouse's catalog. Deleting it revokes
// that grant; the same grant made through the catalog's API before the resource existed stays.
//
// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:categories=lakehouse
// +kubebuilder:metadata:annotations="helm.sh/resource-policy=keep"
// +kubebuilder:printcolumn:name="Relation",type=string,JSONPath=`.spec.relation`
// +kubebuilder:printcolumn:name="Granted",type=string,JSONPath=`.status.granted.user`
// +kubebuilder:printcolumn:name="On",type=string,JSONPath=`.status.granted.object`
// +kubebuilder:printcolumn:name="Ready",type=string,JSONPath=`.status.conditions[?(@.type=="Ready")].status`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`
type LakehouseGrant struct {
	metav1.TypeMeta `json:",inline"`
	// +optional
	metav1.ObjectMeta `json:"metadata,omitempty"`

	// Spec is fixed once the resource exists: declare another grant with another resource.
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="a grant's target, relation and principal are fixed after creation"
	Spec LakehouseGrantSpec `json:"spec"`
	// +optional
	Status LakehouseGrantStatus `json:"status,omitempty"`
}

// LakehouseGrantList is a list of LakehouseGrant.
//
// +kubebuilder:object:root=true
type LakehouseGrantList struct {
	metav1.TypeMeta `json:",inline"`
	// +optional
	metav1.ListMeta `json:"metadata,omitempty"`

	Items []LakehouseGrant `json:"items"`
}

// Declared is the status the operator writes on the resource.
func (g *LakehouseGrant) Declared() *DeclarationStatus { return &g.Status.DeclarationStatus }
