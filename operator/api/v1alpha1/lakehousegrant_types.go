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

// GrantTarget is the object a grant is made on: exactly one of a project, a warehouse or a namespace, each declared
// in this resource's namespace.
// +kubebuilder:validation:XValidation:rule="[has(self.projectRef), has(self.warehouseRef), has(self.__namespace__)].filter(x, x).size() == 1",message="a target is exactly one of projectRef, warehouseRef and namespace"
type GrantTarget struct {
	// ProjectRef names a LakehouseProject whose project the grant is made on.
	// +optional
	ProjectRef *ProjectReference `json:"projectRef,omitempty"`

	// WarehouseRef names a LakehouseWarehouse whose warehouse the grant is made on.
	// +optional
	WarehouseRef *WarehouseReference `json:"warehouseRef,omitempty"`

	// Namespace is a namespace of a declared warehouse the grant is made on.
	// +optional
	Namespace *NamespaceTarget `json:"namespace,omitempty"`
}

// LakehouseGrantSpec is what git declares of one grant: a rung on a project, a warehouse or a namespace, to one
// principal or to the members of one declared role. It is fixed once the resource exists: another grant is another
// resource.
// +kubebuilder:validation:XValidation:rule="has(self.principal) != has(self.roleRef)",message="a grant names exactly one of principal and roleRef"
// +kubebuilder:validation:XValidation:rule="!has(self.target.projectRef) || self.relation != 'admin'",message="a project's administrators are its LakehouseProject's admins"
type LakehouseGrantSpec struct {
	// Target is the object the grant is made on.
	Target GrantTarget `json:"target"`

	// Relation is the rung granted (reader, writer, describer, decider, ...), as the catalog's model names it for the
	// target's kind. A rung the model does not admit for this principal on this object is refused by the catalog, and
	// the refusal is shown on the resource.
	// +kubebuilder:validation:Pattern=`^[a-z_]+$`
	// +kubebuilder:validation:MaxLength=64
	Relation string `json:"relation"`

	// Principal is the one granted, as the catalog names it (dex~alice, or a machine identity such as
	// kubernetes~system:serviceaccount:<namespace>:<name>).
	// +optional
	// +kubebuilder:validation:Pattern=`^[a-z0-9-]+~.+$`
	Principal string `json:"principal,omitempty"`

	// RoleRef names a LakehouseRole in this resource's namespace whose members are granted the rung. The grant waits
	// until that role resource is Ready.
	// +optional
	RoleRef *RoleReference `json:"roleRef,omitempty"`
}

// GrantedObject is where the catalog holds a grant, as the operator last made it: what the resource's deletion
// revokes, after the resources the target and the principal were read from may be gone.
type GrantedObject struct {
	// Kind is the target's kind at the catalog's access doors: project, warehouse or namespace.
	Kind string `json:"kind"`
	// ID is the target's id at those doors (a namespace's is its warehouse and path joined by $).
	ID string `json:"id"`
	// User is the subject the catalog holds the rung for (user:dex~alice, role:<id>#assignee).
	User string `json:"user"`
	// Object is the authorization object the catalog answered the grant on (project:acme, namespace:<uuid>).
	// +optional
	Object string `json:"object,omitempty"`
}

// LakehouseGrantStatus is what the operator found of the grant.
type LakehouseGrantStatus struct {
	DeclarationStatus `json:",inline"`

	// Granted is the grant as the catalog last held it for this resource.
	// +optional
	Granted *GrantedObject `json:"granted,omitempty"`
}

// LakehouseGrant declares one grant on a declared project, warehouse or namespace, made by the catalog as git's.
// Deleting it revokes that grant, and leaves the same rung granted to the same principal at a door before the resource
// existed.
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

	// Spec is fixed once the resource exists.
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
