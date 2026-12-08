// Package operator holds the rask operator's generate step: everything below is written from the code's markers, so the
// resource definitions, the Role and the deep copies cannot drift from the types and the reconcilers.
package operator

//go:generate go tool controller-gen object paths=./api/...
//go:generate go tool controller-gen crd paths=./api/... output:crd:dir=./charts/rask-operator-crds/templates
//go:generate go tool controller-gen rbac:roleName=rask-operator paths=./... output:rbac:dir=./charts/rask-operator/files
