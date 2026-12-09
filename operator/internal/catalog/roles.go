package catalog

import (
	"context"
	"fmt"
	"net/http"
	"strings"

	openapi_types "github.com/oapi-codegen/runtime/types"

	"github.com/AI-Riksarkivet/rask/operator/internal/catalog/doors"
)

// Role is a project's role as git declares it.
type Role struct {
	Project     string
	Name        string
	Description *string
	// Adopt takes over a role of the name that stands in the project and git does not declare.
	Adopt bool
}

// DeclaredRole is the role the declared create answered: as the catalog holds it, with its direct assignees, and whether
// the create made it.
type DeclaredRole struct {
	Role *doors.Role
	// Made says the role was absent and the create made it, with no assignee.
	Made bool
}

// Assignees are the role's direct assignees as the catalog stores them: user:<principal> for a principal, and
// role:<id>#assignee for a role in it.
func (d DeclaredRole) Assignees() []string {
	if d.Role.Assignees == nil {
		return []string{}
	}

	return *d.Role.Assignees
}

// DeclareRole makes the role in its project, marked as git's, or answers the one git declares as it stands, given the
// declared description. The catalog refuses a role of the name that stands and git does not declare, without Adopt,
// and every declared role of a project git does not declare, with the problem NotDeclaredByGit names. A role is found by
// its project and name, the way git names it, so the operator keeps no id of its own.
func (c *Client) DeclareRole(ctx context.Context, wanted Role) (DeclaredRole, error) {
	managed := doors.RoleCreateRequestManagedByGit

	created, err := c.api.CreateRoleManagementV1ProjectsProjectIdRolesPostWithResponse(ctx, wanted.Project,
		&doors.CreateRoleManagementV1ProjectsProjectIdRolesPostParams{},
		doors.RoleCreateRequest{Name: wanted.Name, Description: wanted.Description, ManagedBy: &managed, Adopt: &wanted.Adopt})
	if err != nil {
		return DeclaredRole{}, fmt.Errorf("declaring role %q of project %q: %w", wanted.Name, wanted.Project, err)
	}

	if created.JSON201 != nil {
		return DeclaredRole{Role: created.JSON201, Made: true}, nil
	}

	if created.JSON200 != nil {
		return DeclaredRole{Role: created.JSON200}, nil
	}

	return DeclaredRole{}, refusal(created.HTTPResponse, created.ApplicationproblemJSON400, created.ApplicationproblemJSON503,
		created.ApplicationproblemJSONDefault)
}

// ReadRole is the read door's record of role id of project, or ErrNotFound where the operator may read none. The door
// admits the declaring identity only to a role git declares, and answers 404 for one that does not stand and for one
// its project's doors manage, so the 404 is this identity's absence.
func (c *Client) ReadRole(ctx context.Context, project string, id openapi_types.UUID) (*doors.Role, error) {
	read, err := c.api.GetRoleManagementV1ProjectsProjectIdRolesRoleIdGetWithResponse(ctx, project, id,
		&doors.GetRoleManagementV1ProjectsProjectIdRolesRoleIdGetParams{})
	if err != nil {
		return nil, fmt.Errorf("reading role %s of project %q: %w", id, project, err)
	}

	if read.JSON200 != nil {
		return read.JSON200, nil
	}

	if read.StatusCode() == http.StatusNotFound {
		return nil, ErrNotFound
	}

	return nil, refusal(read.HTTPResponse, read.ApplicationproblemJSON400, read.ApplicationproblemJSON503,
		read.ApplicationproblemJSONDefault)
}

// AssignRole puts principal (dex~alice) in role id of project.
func (c *Client) AssignRole(ctx context.Context, project string, id openapi_types.UUID, principal string) error {
	assigned, err := c.api.AssignRoleManagementV1ProjectsProjectIdRolesRoleIdAssigneesPutWithResponse(ctx, project, id,
		&doors.AssignRoleManagementV1ProjectsProjectIdRolesRoleIdAssigneesPutParams{},
		doors.AssigneeRequest{User: principal})
	if err != nil {
		return fmt.Errorf("putting %q in role %s of project %q: %w", principal, id, project, err)
	}

	return outcome(assigned.JSON200 != nil, assigned.HTTPResponse, assigned.ApplicationproblemJSON400,
		assigned.ApplicationproblemJSON503, assigned.ApplicationproblemJSONDefault)
}

// UnassignRole takes assignee, as the catalog stores it, out of role id of project. The catalog refuses a removal that
// would leave the project with no administrator.
func (c *Client) UnassignRole(ctx context.Context, project string, id openapi_types.UUID, assignee string) error {
	unassigned, err := c.api.UnassignRoleManagementV1ProjectsProjectIdRolesRoleIdAssigneesDeleteWithResponse(ctx, project, id,
		&doors.UnassignRoleManagementV1ProjectsProjectIdRolesRoleIdAssigneesDeleteParams{},
		doors.AssigneeRequest{User: assignee})
	if err != nil {
		return fmt.Errorf("taking %q out of role %s of project %q: %w", assignee, id, project, err)
	}

	return outcome(unassigned.JSON200 != nil, unassigned.HTTPResponse, unassigned.ApplicationproblemJSON400,
		unassigned.ApplicationproblemJSON503, unassigned.ApplicationproblemJSONDefault)
}

// ReleaseRole hands role id of project back to its project's role doors, clearing git's mark; its assignees and every
// grant made to it stay.
func (c *Client) ReleaseRole(ctx context.Context, project string, id openapi_types.UUID) error {
	released, err := c.api.ReleaseRoleManagementV1ProjectsProjectIdRolesRoleIdReleasePostWithResponse(ctx, project, id,
		&doors.ReleaseRoleManagementV1ProjectsProjectIdRolesRoleIdReleasePostParams{})
	if err != nil {
		return fmt.Errorf("releasing role %s of project %q: %w", id, project, err)
	}

	return outcome(released.JSON200 != nil, released.HTTPResponse, released.ApplicationproblemJSON400,
		released.ApplicationproblemJSON503, released.ApplicationproblemJSONDefault)
}

// DeleteRole ends role id of project as the role door does: every grant naming it and made on it is revoked. The catalog
// refuses an end that would leave the project with no administrator.
func (c *Client) DeleteRole(ctx context.Context, project string, id openapi_types.UUID) error {
	deleted, err := c.api.DeleteRoleManagementV1ProjectsProjectIdRolesRoleIdDeleteWithResponse(ctx, project, id,
		&doors.DeleteRoleManagementV1ProjectsProjectIdRolesRoleIdDeleteParams{})
	if err != nil {
		return fmt.Errorf("deleting role %s of project %q: %w", id, project, err)
	}

	return outcome(deleted.JSON200 != nil, deleted.HTTPResponse, deleted.ApplicationproblemJSON400,
		deleted.ApplicationproblemJSON503, deleted.ApplicationproblemJSONDefault)
}

// UserOf is the OpenFGA user the catalog stores for principal: user: and the principal key with every byte outside the
// RFC 3986 unreserved set (A-Za-z0-9 and -._~) percent-encoded, upper-case, as the catalog encodes it. A machine
// identity's colons are encoded, so its grant is read back under this spelling and not its own.
func UserOf(principal string) string {
	const hex = "0123456789ABCDEF"

	var encoded strings.Builder
	encoded.WriteString("user:")

	for _, b := range []byte(principal) {
		if unreserved(b) {
			encoded.WriteByte(b)

			continue
		}

		encoded.WriteByte('%')
		encoded.WriteByte(hex[b>>4])
		encoded.WriteByte(hex[b&0x0f])
	}

	return encoded.String()
}

// unreserved says whether b is in RFC 3986's unreserved set, which percent-encoding leaves as it is.
func unreserved(b byte) bool {
	switch {
	case 'a' <= b && b <= 'z', 'A' <= b && b <= 'Z', '0' <= b && b <= '9':
		return true
	default:
		return b == '-' || b == '.' || b == '_' || b == '~'
	}
}
