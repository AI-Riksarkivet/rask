// Package catalog calls the lakehouse catalog's doors as the operator's own ServiceAccount: the only way the operator
// changes anything (ADR 0235 §2). It holds no credential of its own; every request carries the pod's projected token.
package catalog

import (
	"context"
	"errors"
	"fmt"
	"net/http"

	"github.com/AI-Riksarkivet/rask/operator/internal/catalog/doors"
	"github.com/AI-Riksarkivet/rask/operator/internal/identity"
)

// ProblemError is a refusal the catalog answered, as its problem body (RFC 9457) names it.
type ProblemError struct {
	Status int
	Type   string
	Title  string
	Detail string
}

func (p *ProblemError) Error() string {
	return fmt.Sprintf("the catalog answered %d %s: %s", p.Status, p.Type, p.Detail)
}

// ErrUnexpectedAnswer is an answer the catalog's published document does not describe.
var ErrUnexpectedAnswer = errors.New("the catalog answered outside its published document")

// ErrUnavailable is an answer that says nothing about the request: the catalog failed, was busy, or did not take the
// pod's token as it stands. The same request is sent again later.
var ErrUnavailable = errors.New("the catalog could not answer now")

// NotAsDeclaredError is a project the catalog's read door answers otherwise than the resource declares it.
type NotAsDeclaredError struct {
	ID        string
	Project   string
	ManagedBy string
}

func (e *NotAsDeclaredError) Error() string {
	return fmt.Sprintf("the catalog answers project %q as %q managed by %q, not %q managed by git", e.ID, e.Project, e.ManagedBy, e.ID)
}

// Client calls the catalog's doors.
type Client struct {
	api *doors.ClientWithResponses
}

// New is a client of the catalog at baseURL whose every request presents the token in tokenFile. transport carries the
// request, so telemetry can wrap it; nil is the default transport.
func New(baseURL, tokenFile string, transport http.RoundTripper) (*Client, error) {
	signed, err := identity.Transport(tokenFile, transport)
	if err != nil {
		return nil, fmt.Errorf("presenting the catalog's token: %w", err)
	}

	api, err := doors.NewClientWithResponses(baseURL, doors.WithHTTPClient(&http.Client{Transport: signed}))
	if err != nil {
		return nil, fmt.Errorf("building the catalog client: %w", err)
	}

	return &Client{api: api}, nil
}

// DeclareProject makes the project id exist in the catalog, marked as managed by git, and returns the catalog's record
// of it as its read door answers. A project the read door already answers is not written again, so a reconcile of a
// project that stands as declared sends no write; the read door answers the operator only what git declares, so one
// that stands unmarked is sent to the create door, which refuses it.
func (c *Client) DeclareProject(ctx context.Context, id string) (*doors.ProjectResponse, error) {
	read, err := c.readProject(ctx, id)
	if !errors.Is(err, errNotFound) {
		return asDeclared(id, read, err)
	}

	managed := doors.CreateProjectRequestManagedByGit

	created, err := c.api.CreateProjectManagementV1ProjectsPostWithResponse(
		ctx,
		&doors.CreateProjectManagementV1ProjectsPostParams{},
		doors.CreateProjectRequest{Id: id, ManagedBy: &managed},
	)
	if err != nil {
		return nil, fmt.Errorf("declaring project %q: %w", id, err)
	}

	if created.JSON200 == nil {
		return nil, refusal(created.HTTPResponse, created.ApplicationproblemJSON400, created.ApplicationproblemJSON503,
			created.ApplicationproblemJSONDefault)
	}

	readBack, err := c.readProject(ctx, id)

	return asDeclared(id, readBack, err)
}

// errNotFound is the read door's answer that it holds no project of the id this caller may read.
var errNotFound = errors.New("no such project")

// readProject is the read door's record of project id.
func (c *Client) readProject(ctx context.Context, id string) (*doors.ProjectResponse, error) {
	read, err := c.api.GetProjectManagementV1ProjectsProjectIdGetWithResponse(ctx, id,
		&doors.GetProjectManagementV1ProjectsProjectIdGetParams{})
	if err != nil {
		return nil, fmt.Errorf("reading project %q: %w", id, err)
	}

	if read.JSON200 != nil {
		return read.JSON200, nil
	}

	if read.StatusCode() == http.StatusNotFound {
		return nil, errNotFound
	}

	return nil, refusal(read.HTTPResponse, read.ApplicationproblemJSON400, read.ApplicationproblemJSON503,
		read.ApplicationproblemJSONDefault)
}

// asDeclared is record when it is project id managed by git, and the error saying how it differs when it is not.
func asDeclared(id string, record *doors.ProjectResponse, err error) (*doors.ProjectResponse, error) {
	if errors.Is(err, errNotFound) {
		return nil, &NotAsDeclaredError{ID: id}
	}

	if err != nil {
		return nil, err
	}

	managedBy := ""
	if record.ManagedBy != nil {
		managedBy = string(*record.ManagedBy)
	}

	if record.Project != id || managedBy != string(doors.ProjectResponseManagedByGit) {
		return nil, &NotAsDeclaredError{ID: id, Project: record.Project, ManagedBy: managedBy}
	}

	return record, nil
}

// refusal is what the catalog's problem answer amounts to: a refusal of the request itself, or, for an answer that
// says nothing about the request (a server failure, a shed request, a token it did not take), ErrUnavailable.
func refusal(answer *http.Response, problems ...*doors.ProblemDetails) error {
	if transient(answer.StatusCode) {
		return fmt.Errorf("%w: %s", ErrUnavailable, answer.Status)
	}

	for _, p := range problems {
		if p != nil {
			return &ProblemError{Status: p.Status, Type: p.Type, Title: p.Title, Detail: p.Detail}
		}
	}

	return fmt.Errorf("%w: %s", ErrUnexpectedAnswer, answer.Status)
}

// transient says whether an answer of status is one the same request may not meet again: a server failure, a timeout,
// a shed request, or a token the catalog did not authenticate (the kubelet replaces it before it expires).
func transient(status int) bool {
	switch status {
	case http.StatusUnauthorized, http.StatusRequestTimeout, http.StatusTooManyRequests:
		return true
	default:
		return status >= http.StatusInternalServerError
	}
}
