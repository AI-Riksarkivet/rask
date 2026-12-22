package catalog

import (
	"context"
	"fmt"

	"rask.dev/operator/internal/catalog/doors"
)

// ReadPolicy is the settings of project id's own maintenance policy, or nil where it has none.
func (c *Client) ReadPolicy(ctx context.Context, id string) (*doors.PolicyRequest, error) {
	read, err := c.api.DescribeProjectPolicyManagementV1ProjectIdPolicyDescribePostWithResponse(ctx, id,
		&doors.DescribeProjectPolicyManagementV1ProjectIdPolicyDescribePostParams{})
	if err != nil {
		return nil, fmt.Errorf("reading the maintenance policy of project %q: %w", id, err)
	}

	if read.JSON200 == nil {
		return nil, refusal(read.HTTPResponse, read.ApplicationproblemJSON400, read.ApplicationproblemJSON503,
			read.ApplicationproblemJSONDefault)
	}

	// Both answers decode as this one, and only `set` tells them apart.
	held, err := read.JSON200.AsPolicyResponse()
	if err != nil {
		return nil, fmt.Errorf("%w: the maintenance policy of project %q: %w", ErrUnexpectedAnswer, id, err)
	}

	if !bool(held.Set) {
		return nil, nil
	}

	return &doors.PolicyRequest{
		RetentionDays:          held.RetentionDays,
		RetainVersions:         held.RetainVersions,
		CleanupEnabled:         held.CleanupEnabled,
		CompactEnabled:         held.CompactEnabled,
		OptimizeIndicesEnabled: held.OptimizeIndicesEnabled,
		CompactIntervalHours:   held.CompactIntervalHours,
		TargetRowsPerFragment:  held.TargetRowsPerFragment,
	}, nil
}

// SetPolicy sets project id's maintenance policy. The door keeps a field the request leaves out, so wanted names every
// one; a nil number is sent as null, which clears it.
func (c *Client) SetPolicy(ctx context.Context, id string, wanted doors.PolicyRequest) error {
	set, err := c.api.SetProjectPolicyManagementV1ProjectIdPolicySetPostWithResponse(ctx, id,
		&doors.SetProjectPolicyManagementV1ProjectIdPolicySetPostParams{}, wanted)
	if err != nil {
		return fmt.Errorf("setting the maintenance policy of project %q: %w", id, err)
	}

	return outcome(set.JSON200 != nil, set.HTTPResponse, set.ApplicationproblemJSON400,
		set.ApplicationproblemJSON503, set.ApplicationproblemJSONDefault)
}

// DeletePolicy removes project id's maintenance policy.
func (c *Client) DeletePolicy(ctx context.Context, id string) error {
	deleted, err := c.api.DeleteProjectPolicyManagementV1ProjectIdPolicyDeletePostWithResponse(ctx, id,
		&doors.DeleteProjectPolicyManagementV1ProjectIdPolicyDeletePostParams{})
	if err != nil {
		return fmt.Errorf("removing the maintenance policy of project %q: %w", id, err)
	}

	return outcome(deleted.JSON200 != nil, deleted.HTTPResponse, deleted.ApplicationproblemJSON400,
		deleted.ApplicationproblemJSON503, deleted.ApplicationproblemJSONDefault)
}
