package catalog

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"

	"github.com/AI-Riksarkivet/rask/operator/internal/catalog/doors"
)

// The kinds of object a grant is made on at the catalog's access doors.
const (
	KindProject   = "project"
	KindWarehouse = "warehouse"
	KindNamespace = "namespace"
)

// Access is one rung on an object at the catalog's access doors, to one subject.
type Access struct {
	// Kind is the object's kind (KindProject, KindWarehouse, KindNamespace), and ID its id at those doors.
	Kind, ID string
	// User is the subject: a principal (dex~alice) or a role's members (role:<id>#assignee).
	User string
	// Relation is the rung.
	Relation string
}

// Outcome is what a grant or revoke made of a rung: the object and subject as the catalog names them, and whether the
// request changed what the catalog holds.
type Outcome struct {
	Object, User string
	// Changed is false for a grant of a rung the subject held, or a revoke of one git never granted.
	Changed bool
}

// errUnknownKind is a kind of object no access door serves.
var errUnknownKind = errors.New("no access door serves this kind")

// accessDoor sends one access door's request. Every access door takes the same body and answers the same document.
type accessDoor func(ctx context.Context, id string, body doors.AccessGrantRequest) (*http.Response, error)

// generatedDoor is a generated access door, whose parameters are its own type.
type generatedDoor[P any] func(ctx context.Context, id string, params *P, body doors.AccessGrantRequest, editors ...doors.RequestEditorFn) (*http.Response, error)

// door sends through a generated access door with no parameters, so the catalog reads ids by its own delimiter.
func door[P any](send generatedDoor[P]) accessDoor {
	return func(ctx context.Context, id string, body doors.AccessGrantRequest) (*http.Response, error) {
		return send(ctx, id, nil, body)
	}
}

// GrantAccess grants the rung as git's grant. A rung the subject already holds, git's or a door's, is left as it is
// and answered unchanged.
func (c *Client) GrantAccess(ctx context.Context, a Access) (Outcome, error) {
	return c.access(ctx, a, false)
}

// RevokeAccess takes back the rung git granted. A rung granted at a door is left, and answered unchanged.
func (c *Client) RevokeAccess(ctx context.Context, a Access) (Outcome, error) {
	return c.access(ctx, a, true)
}

// access grants a's rung, or revokes it, through the access door of its kind.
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

// through sends a's request through send, and reads what the door answered.
func through(ctx context.Context, send accessDoor, doing string, a Access) (Outcome, error) {
	answer, err := send(ctx, a.ID, doors.AccessGrantRequest{User: a.User, Relation: a.Relation})
	if err != nil {
		return Outcome{}, fmt.Errorf("%s %q %s on %s %q: %w", doing, a.User, a.Relation, a.Kind, a.ID, err)
	}

	defer func() { _ = answer.Body.Close() }()

	if answer.StatusCode != http.StatusOK {
		var problem doors.ProblemDetails
		if body, err := io.ReadAll(answer.Body); err == nil && json.Unmarshal(body, &problem) == nil && problem.Type != "" {
			return Outcome{}, refusal(answer, &problem)
		}

		return Outcome{}, refusal(answer)
	}

	var granted doors.AccessGrantResponse
	if err := json.NewDecoder(answer.Body).Decode(&granted); err != nil {
		return Outcome{}, fmt.Errorf("%w: %s %q %s on %s %q: %w", ErrUnexpectedAnswer, doing, a.User, a.Relation, a.Kind, a.ID, err)
	}

	return Outcome{Object: granted.Object, User: granted.User, Changed: granted.Changed}, nil
}
