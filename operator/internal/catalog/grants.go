package catalog

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"

	"rask.dev/operator/internal/catalog/doors"
)

// The kinds of object a grant is made on at the catalog's access doors.
const (
	KindProject   = "project"
	KindWarehouse = "warehouse"
	KindNamespace = "namespace"
)

// Access is one rung on an object at the catalog's access doors, to one subject.
type Access struct {
	Kind, ID string
	// User is a principal (dex~alice) or a role's members (role:<id>#assignee).
	User string
	// Relation is the rung.
	Relation string
}

// Outcome is what a grant or revoke did, with the object and subject as the catalog names them.
type Outcome struct {
	Object, User string
	// Changed is false for a grant of a rung the subject held, or a revoke of one git never granted.
	Changed bool
}

var errUnknownKind = errors.New("no access door serves this kind")

type accessDoor func(ctx context.Context, id string, body doors.AccessGrantRequest) (*http.Response, error)

type generatedDoor[P any] func(ctx context.Context, id string, params *P, body doors.AccessGrantRequest, editors ...doors.RequestEditorFn) (*http.Response, error)

// door sends through a generated access door with nil parameters, so the catalog reads ids by its default delimiter.
func door[P any](send generatedDoor[P]) accessDoor {
	return func(ctx context.Context, id string, body doors.AccessGrantRequest) (*http.Response, error) {
		return send(ctx, id, nil, body)
	}
}

// GrantAccess grants the rung as git's grant. A rung the subject already holds is answered unchanged.
func (c *Client) GrantAccess(ctx context.Context, a Access) (Outcome, error) {
	return c.access(ctx, a, false)
}

// RevokeAccess takes back the rung git granted. A rung granted at a door is left, and answered unchanged.
func (c *Client) RevokeAccess(ctx context.Context, a Access) (Outcome, error) {
	return c.access(ctx, a, true)
}

func (c *Client) access(ctx context.Context, a Access, revoking bool) (Outcome, error) {
	raw := c.api.ClientInterface
	byKind := map[string][2]accessDoor{
		KindProject: {
			door(raw.GrantProjectAccessManagementV1ProjectsIdAccessGrantPost),
			door(raw.RevokeProjectAccessManagementV1ProjectsIdAccessRevokePost),
		},
		KindWarehouse: {
			door(raw.GrantWarehouseAccessManagementV1WarehouseIdAccessGrantPost),
			door(raw.RevokeWarehouseAccessManagementV1WarehouseIdAccessRevokePost),
		},
		KindNamespace: {
			door(raw.GrantNamespaceAccessManagementV1NamespaceIdAccessGrantPost),
			door(raw.RevokeNamespaceAccessManagementV1NamespaceIdAccessRevokePost),
		},
	}

	pair, ok := byKind[a.Kind]
	if !ok {
		return Outcome{}, fmt.Errorf("%w: %q", errUnknownKind, a.Kind)
	}

	if revoking {
		return through(ctx, pair[1], "revoking", a)
	}

	return through(ctx, pair[0], "granting", a)
}

func through(ctx context.Context, send accessDoor, doing string, a Access) (Outcome, error) {
	answer, err := send(ctx, a.ID, doors.AccessGrantRequest{User: a.User, Relation: a.Relation})
	if err != nil {
		return Outcome{}, fmt.Errorf("%s %q %s on %s %q: %w", doing, a.User, a.Relation, a.Kind, a.ID, err)
	}

	defer func() { _ = answer.Body.Close() }()

	if answer.StatusCode != http.StatusOK {
		return Outcome{}, refusalIn(answer)
	}

	var granted doors.AccessGrantResponse
	if err := json.NewDecoder(answer.Body).Decode(&granted); err != nil {
		return Outcome{}, fmt.Errorf("%w: %s %q %s on %s %q: %w", ErrUnexpectedAnswer, doing, a.User, a.Relation, a.Kind, a.ID, err)
	}

	return Outcome{Object: granted.Object, User: granted.User, Changed: granted.Changed}, nil
}

// refusalIn is refusal for an answer whose body is not parsed yet.
func refusalIn(answer *http.Response) error {
	var problem doors.ProblemDetails
	if body, err := io.ReadAll(answer.Body); err == nil && json.Unmarshal(body, &problem) == nil && problem.Type != "" {
		return refusal(answer, &problem)
	}

	return refusal(answer)
}

type declaredDoor func(ctx context.Context, id string) (*http.Response, error)

type generatedRead[P any] func(ctx context.Context, id string, params *P, editors ...doors.RequestEditorFn) (*http.Response, error)

// read is door for a generated declared-grants door.
func read[P any](send generatedRead[P]) declaredDoor {
	return func(ctx context.Context, id string) (*http.Response, error) {
		return send(ctx, id, nil)
	}
}

// DeclaredGrants are the rungs git granted on the object of kind and id and has not taken back, each with whether the
// catalog still holds it. It is ErrNotFound for a namespace that does not stand.
func (c *Client) DeclaredGrants(ctx context.Context, kind, id string) ([]doors.DeclaredGrant, error) {
	raw := c.api.ClientInterface
	byKind := map[string]declaredDoor{
		KindProject:   read(raw.ProjectDeclaredGrantsManagementV1ProjectsIdAccessDeclaredGet),
		KindWarehouse: read(raw.WarehouseDeclaredGrantsManagementV1WarehouseIdAccessDeclaredGet),
		KindNamespace: read(raw.NamespaceDeclaredGrantsManagementV1NamespaceIdAccessDeclaredGet),
	}

	send, ok := byKind[kind]
	if !ok {
		return nil, fmt.Errorf("%w: %q", errUnknownKind, kind)
	}

	answer, err := send(ctx, id)
	if err != nil {
		return nil, fmt.Errorf("reading the grants git declared on %s %q: %w", kind, id, err)
	}

	defer func() { _ = answer.Body.Close() }()

	if answer.StatusCode != http.StatusOK {
		return nil, refusalIn(answer)
	}

	var listed doors.DeclaredGrantList
	if err := json.NewDecoder(answer.Body).Decode(&listed); err != nil {
		return nil, fmt.Errorf("%w: reading the grants git declared on %s %q: %w", ErrUnexpectedAnswer, kind, id, err)
	}

	return listed.Grants, nil
}
