package controller

import (
	"errors"
	"fmt"
	"strings"
)

// Declarable is the project and warehouse ids the resources of one Kubernetes namespace may declare, each entry an exact
// id or a prefix ending in `*` (`team-a-*`; `*` alone is every id). The operator is one identity at the catalog for
// every namespace it watches, so this list is what keeps one team from declaring another's objects.
type Declarable struct {
	Projects   []string `json:"projects"`
	Warehouses []string `json:"warehouses"`
}

// Scope is what each watched namespace may declare; a namespace it does not name may declare nothing.
type Scope map[string]Declarable

var errBadPattern = errors.New("an id pattern is an exact id or a prefix ending in *")

// Validate refuses a list entry that is empty or carries `*` anywhere but at its end.
func (s Scope) Validate() error {
	for namespace, declarable := range s {
		for _, pattern := range append(append([]string{}, declarable.Projects...), declarable.Warehouses...) {
			if pattern == "" || strings.Contains(strings.TrimSuffix(pattern, "*"), "*") {
				return fmt.Errorf("%w: %q of namespace %s", errBadPattern, pattern, namespace)
			}
		}
	}

	return nil
}

// project says whether namespace may declare project id.
func (s Scope) project(namespace, id string) bool {
	return matches(s[namespace].Projects, id)
}

// warehouse says whether namespace may declare warehouse id.
func (s Scope) warehouse(namespace, id string) bool {
	return matches(s[namespace].Warehouses, id)
}

func matches(patterns []string, id string) bool {
	for _, pattern := range patterns {
		if prefix, ok := strings.CutSuffix(pattern, "*"); ok && strings.HasPrefix(id, prefix) || pattern == id {
			return true
		}
	}

	return false
}

// outOfScope is the message a resource reports whose namespace may not declare object.
func outOfScope(namespace, object string) string {
	return fmt.Sprintf("namespace %s is not allowed to declare %s (the operator's watchNamespaces list); this resource changes nothing",
		namespace, object)
}
