// Package operator holds the generate step that writes the deep copies, the resource definitions and the Role from the
// code's markers.
package operator

//go:generate go tool controller-gen object paths=./api/...
//go:generate go tool controller-gen crd paths=./api/... output:crd:dir=./charts/rask-operator-crds/templates
//go:generate go tool controller-gen rbac:roleName=rask-operator paths=./... output:rbac:dir=./charts/rask-operator/files
