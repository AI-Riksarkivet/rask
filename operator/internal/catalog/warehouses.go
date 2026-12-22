package catalog

import (
	"context"
	"fmt"
	"net/http"

	"rask.dev/operator/internal/catalog/doors"
)

// Warehouse is a warehouse as git declares it.
type Warehouse struct {
	ID        string
	Project   string
	Bucket    string
	Protected bool
	// Profile is what a drop under the warehouse does; mode estate clears the warehouse's own.
	Profile doors.DeleteProfile
	// Adopt takes over a warehouse of the project that stands and git does not declare.
	Adopt bool
}

// ReadWarehouse is the read door's record of warehouse id, or ErrNotFound where none stands that git declares. The door
// answers the operator 403 in that case, and the same 403 where the operator lacks its role, which Client.Authorized
// tells apart.
func (c *Client) ReadWarehouse(ctx context.Context, id string) (*doors.WarehouseResponse, error) {
	read, err := c.api.GetWarehouseManagementV1WarehousesWarehouseIdGetWithResponse(ctx, id,
		&doors.GetWarehouseManagementV1WarehousesWarehouseIdGetParams{})
	if err != nil {
		return nil, fmt.Errorf("reading warehouse %q: %w", id, err)
	}

	if read.JSON200 != nil {
		return read.JSON200, nil
	}

	if read.StatusCode() == http.StatusForbidden && problemOf([]*doors.ProblemDetails{read.ApplicationproblemJSONDefault}) != nil {
		return nil, ErrNotFound
	}

	return nil, refusal(read.HTTPResponse, read.ApplicationproblemJSON400, read.ApplicationproblemJSON503,
		read.ApplicationproblemJSONDefault)
}

// CreateWarehouse makes the warehouse, marked as git's, or sets the protection and delete profile of one git already
// declares. The catalog refuses one that stands in another project or on another bucket, a bucket another warehouse
// holds, and, without Adopt, one git does not declare, with the problem NotDeclaredByGit names.
func (c *Client) CreateWarehouse(ctx context.Context, wanted Warehouse) error {
	managed := doors.CreateWarehouseRequestManagedByGit

	created, err := c.api.CreateWarehouseManagementV1WarehousesPostWithResponse(ctx,
		&doors.CreateWarehouseManagementV1WarehousesPostParams{},
		doors.CreateWarehouseRequest{
			Id:            wanted.ID,
			Project:       wanted.Project,
			Bucket:        &wanted.Bucket,
			Protected:     &wanted.Protected,
			DeleteProfile: &wanted.Profile,
			ManagedBy:     &managed,
			Adopt:         &wanted.Adopt,
		})
	if err != nil {
		return fmt.Errorf("declaring warehouse %q: %w", wanted.ID, err)
	}

	return outcome(created.JSON200 != nil, created.HTTPResponse, created.ApplicationproblemJSON400,
		created.ApplicationproblemJSON503, created.ApplicationproblemJSONDefault)
}

// SetWarehouseActive activates or deactivates warehouse id.
func (c *Client) SetWarehouseActive(ctx context.Context, id string, active bool) error {
	if active {
		activated, err := c.api.ActivateWarehouseManagementV1WarehousesWarehouseIdActivatePostWithResponse(ctx, id,
			&doors.ActivateWarehouseManagementV1WarehousesWarehouseIdActivatePostParams{})
		if err != nil {
			return fmt.Errorf("activating warehouse %q: %w", id, err)
		}

		return outcome(activated.JSON200 != nil, activated.HTTPResponse, activated.ApplicationproblemJSON400,
			activated.ApplicationproblemJSON503, activated.ApplicationproblemJSONDefault)
	}

	deactivated, err := c.api.DeactivateWarehouseManagementV1WarehousesWarehouseIdDeactivatePostWithResponse(ctx, id,
		&doors.DeactivateWarehouseManagementV1WarehousesWarehouseIdDeactivatePostParams{})
	if err != nil {
		return fmt.Errorf("deactivating warehouse %q: %w", id, err)
	}

	return outcome(deactivated.JSON200 != nil, deactivated.HTTPResponse, deactivated.ApplicationproblemJSON400,
		deactivated.ApplicationproblemJSON503, deactivated.ApplicationproblemJSONDefault)
}

// SetWarehouseProtection sets or clears warehouse id's deletion protection.
func (c *Client) SetWarehouseProtection(ctx context.Context, id string, protected bool) error {
	set, err := c.api.SetWarehouseProtectionManagementV1WarehousesWarehouseIdProtectionPostWithResponse(ctx, id,
		&doors.SetWarehouseProtectionManagementV1WarehousesWarehouseIdProtectionPostParams{},
		doors.SetProtectionRequest{Protected: protected})
	if err != nil {
		return fmt.Errorf("setting the protection of warehouse %q: %w", id, err)
	}

	return outcome(set.JSON200 != nil, set.HTTPResponse, set.ApplicationproblemJSON400,
		set.ApplicationproblemJSON503, set.ApplicationproblemJSONDefault)
}

// ManagedAccess says whether managed access is on for warehouse id.
func (c *Client) ManagedAccess(ctx context.Context, id string) (bool, error) {
	read, err := c.api.GetWarehouseManagedAccessManagementV1WarehouseIdManagedAccessDescribePostWithResponse(ctx, id,
		&doors.GetWarehouseManagedAccessManagementV1WarehouseIdManagedAccessDescribePostParams{})
	if err != nil {
		return false, fmt.Errorf("reading the managed access of warehouse %q: %w", id, err)
	}

	if read.JSON200 != nil {
		return read.JSON200.ManagedAccess, nil
	}

	return false, refusal(read.HTTPResponse, read.ApplicationproblemJSON400, read.ApplicationproblemJSON503,
		read.ApplicationproblemJSONDefault)
}

// SetManagedAccess switches managed access on or off for warehouse id.
func (c *Client) SetManagedAccess(ctx context.Context, id string, enabled bool) error {
	set, err := c.api.SetWarehouseManagedAccessManagementV1WarehouseIdManagedAccessSetPostWithResponse(ctx, id,
		&doors.SetWarehouseManagedAccessManagementV1WarehouseIdManagedAccessSetPostParams{},
		doors.ManagedAccessRequest{Enabled: enabled})
	if err != nil {
		return fmt.Errorf("setting the managed access of warehouse %q: %w", id, err)
	}

	return outcome(set.JSON200 != nil, set.HTTPResponse, set.ApplicationproblemJSON400,
		set.ApplicationproblemJSON503, set.ApplicationproblemJSONDefault)
}

// ReleaseWarehouse hands warehouse id back to its doors, clearing git's mark; its tables, bucket and grants stay.
func (c *Client) ReleaseWarehouse(ctx context.Context, id string) error {
	released, err := c.api.ReleaseWarehouseManagementV1WarehousesWarehouseIdReleasePostWithResponse(ctx, id,
		&doors.ReleaseWarehouseManagementV1WarehousesWarehouseIdReleasePostParams{})
	if err != nil {
		return fmt.Errorf("releasing warehouse %q: %w", id, err)
	}

	return outcome(released.JSON200 != nil, released.HTTPResponse, released.ApplicationproblemJSON400,
		released.ApplicationproblemJSON503, released.ApplicationproblemJSONDefault)
}

// DeleteWarehouse deletes warehouse id with no cascade, no force and no purge of its bucket, so a protected or
// non-empty warehouse is refused and stays, and its bucket is kept.
func (c *Client) DeleteWarehouse(ctx context.Context, id string) error {
	deleted, err := c.api.DeleteWarehouseManagementV1WarehousesWarehouseIdDeleteWithResponse(ctx, id,
		&doors.DeleteWarehouseManagementV1WarehousesWarehouseIdDeleteParams{})
	if err != nil {
		return fmt.Errorf("deleting warehouse %q: %w", id, err)
	}

	return outcome(deleted.JSON200 != nil, deleted.HTTPResponse, deleted.ApplicationproblemJSON400,
		deleted.ApplicationproblemJSON503, deleted.ApplicationproblemJSONDefault)
}
