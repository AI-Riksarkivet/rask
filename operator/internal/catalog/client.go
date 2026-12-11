// Package catalog calls the lakehouse catalog's doors as the operator's own ServiceAccount: the only way the operator
// changes anything (ADR 0235 §2). It holds no credential of its own; every request carries the pod's projected token.
package catalog

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"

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

// notDeclaredByGit ends the problem type a declared create answers when the object stands and git does not declare it.
const notDeclaredByGit = "/notdeclaredbygiterror"

// NotDeclaredByGit says whether err is a create door's refusal of an object that stands and git does not declare.
func NotDeclaredByGit(err error) bool {
	problem, ok := errors.AsType[*ProblemError](err)

	return ok && strings.HasSuffix(problem.Type, notDeclaredByGit)
}

// ErrUnexpectedAnswer is an answer the catalog's published document does not describe.
var ErrUnexpectedAnswer = errors.New("the catalog answered outside its published document")

// ErrUnavailable is an answer that says nothing about the request: the catalog failed, was busy, or did not take the
// pod's token as it stands. The same request is sent again later.
var ErrUnavailable = errors.New("the catalog could not answer now")

// ErrNotFound is a door's answer that it holds no object of the id the operator may act on: none stands, or the one
// that stands is not git's, which every door but the declared create answers the operator as absent. Only the
// catalog's own problem document is read so; a bare 404 from something between the operator and the catalog is not.
var ErrNotFound = errors.New("no object of this id is git's")

// ErrNotPermitted is the catalog's refusal of a door that answers the declaring identity for any well-formed id: the
// operator's account no longer holds the estate role `operator`, so an absence it was answered proves nothing.
var ErrNotPermitted = errors.New("the catalog does not take the operator as the declaring identity")

// The bounds on a call to the catalog.
const (
	// requestTimeout ends a call the catalog does not answer, so one hung connection cannot hold a reconcile, and
	// with it every resource of its kind, forever.
	requestTimeout = 30 * time.Second
	// idleTimeout closes a kept-alive connection before the catalog does: its server closes one idle for 5 s, and a
	// request sent on a connection the server is closing fails with EOF, which a POST is not retried on.
	idleTimeout = 3 * time.Second
)

// AdminRung is the project rung an administrator holds.
const AdminRung = "admin"

// Member is one direct grant of a project rung, administrator or member, made at the project's members door.
type Member struct {
	// User is the grant's subject as the catalog stores it (user:dex~alice), which a revoke sends back verbatim.
	User string
	// Git says the declaring identity granted it, so its revoke takes it back; a grant made at a door it leaves.
	Git bool
}

// Client calls the catalog's doors.
type Client struct {
	api *doors.ClientWithResponses
}

// New is a client of the catalog at baseURL whose every request presents the token in tokenFile. wrap, where given,
// wraps the transport that carries each request, so telemetry can observe it.
func New(baseURL, tokenFile string, wrap func(http.RoundTripper) http.RoundTripper) (*Client, error) {
	var carrier http.RoundTripper = transport()
	if wrap != nil {
		carrier = wrap(carrier)
	}

	signed, err := identity.Transport(tokenFile, carrier)
	if err != nil {
		return nil, fmt.Errorf("presenting the catalog's token: %w", err)
	}

	api, err := doors.NewClientWithResponses(baseURL, doors.WithHTTPClient(&http.Client{Transport: signed, Timeout: requestTimeout}))
	if err != nil {
		return nil, fmt.Errorf("building the catalog client: %w", err)
	}

	return &Client{api: api}, nil
}

// transport is the default transport with idle connections closed before the catalog closes them.
func transport() *http.Transport {
	base, ok := http.DefaultTransport.(*http.Transport)
	if !ok {
		return &http.Transport{Proxy: http.ProxyFromEnvironment, IdleConnTimeout: idleTimeout}
	}

	carrier := base.Clone()
	carrier.IdleConnTimeout = idleTimeout

	return carrier
}

// ReadProject is the read door's record of project id, or ErrNotFound where the operator may read none.
func (c *Client) ReadProject(ctx context.Context, id string) (*doors.ProjectResponse, error) {
	read, err := c.api.GetProjectManagementV1ProjectsProjectIdGetWithResponse(ctx, id,
		&doors.GetProjectManagementV1ProjectsProjectIdGetParams{})
	if err != nil {
		return nil, fmt.Errorf("reading project %q: %w", id, err)
	}

	if read.JSON200 != nil {
		return read.JSON200, nil
	}

	return nil, refusal(read.HTTPResponse, read.ApplicationproblemJSON400, read.ApplicationproblemJSON503,
		read.ApplicationproblemJSONDefault)
}

// CreateProject makes project id, marked as git's. With adopt it takes over one that stands; without it, one that
// stands is refused with the problem NotDeclaredByGit names.
func (c *Client) CreateProject(ctx context.Context, id string, adopt bool) error {
	managed := doors.CreateProjectRequestManagedByGit

	created, err := c.api.CreateProjectManagementV1ProjectsPostWithResponse(ctx,
		&doors.CreateProjectManagementV1ProjectsPostParams{},
		doors.CreateProjectRequest{Id: id, ManagedBy: &managed, Adopt: &adopt})
	if err != nil {
		return fmt.Errorf("declaring project %q: %w", id, err)
	}

	return outcome(created.JSON200 != nil, created.HTTPResponse, created.ApplicationproblemJSON400,
		created.ApplicationproblemJSON503, created.ApplicationproblemJSONDefault)
}

// SetProtection sets or clears project id's deletion protection.
func (c *Client) SetProtection(ctx context.Context, id string, protected bool) error {
	set, err := c.api.SetProjectProtectionManagementV1ProjectsProjectIdProtectionPostWithResponse(ctx, id,
		&doors.SetProjectProtectionManagementV1ProjectsProjectIdProtectionPostParams{},
		doors.SetProtectionRequest{Protected: protected})
	if err != nil {
		return fmt.Errorf("setting the protection of project %q: %w", id, err)
	}

	return outcome(set.JSON200 != nil, set.HTTPResponse, set.ApplicationproblemJSON400,
		set.ApplicationproblemJSON503, set.ApplicationproblemJSONDefault)
}

// Members are project id's direct grants of rung.
func (c *Client) Members(ctx context.Context, id string, rung doors.Rung) ([]Member, error) {
	listed, err := c.api.ListMembersManagementV1ProjectsProjectIdMembersGetWithResponse(ctx, id,
		&doors.ListMembersManagementV1ProjectsProjectIdMembersGetParams{})
	if err != nil {
		return nil, fmt.Errorf("reading the members of project %q: %w", id, err)
	}

	if listed.JSON200 == nil {
		return nil, refusal(listed.HTTPResponse, listed.ApplicationproblemJSON400, listed.ApplicationproblemJSON503,
			listed.ApplicationproblemJSONDefault)
	}

	return members(listed.JSON200, rung), nil
}

// Authorized proves that the catalog still takes the operator as the declaring identity, through project's members
// door: it answers that identity for any well-formed project id, standing or not, and refuses every caller without a
// rung on the project, so its 200 is positive proof and its refusal ErrNotPermitted. An absence the operator is
// answered elsewhere is read as one only once this holds.
func (c *Client) Authorized(ctx context.Context, project string) error {
	listed, err := c.api.ListMembersManagementV1ProjectsProjectIdMembersGetWithResponse(ctx, project,
		&doors.ListMembersManagementV1ProjectsProjectIdMembersGetParams{})
	if err != nil {
		return fmt.Errorf("proving the operator's role at the members of project %q: %w", project, err)
	}

	if listed.JSON200 != nil {
		return nil
	}

	err = refusal(listed.HTTPResponse, listed.ApplicationproblemJSON400, listed.ApplicationproblemJSON503,
		listed.ApplicationproblemJSONDefault)
	if problem, ok := errors.AsType[*ProblemError](err); errors.Is(err, ErrNotFound) || ok && problem.Status == http.StatusForbidden {
		return fmt.Errorf("%w: the members of project %q refused it", ErrNotPermitted, project)
	}

	return err
}

// GrantMember grants principal (dex~alice, or role:<id>#assignee) rung on project id, as git's grant.
func (c *Client) GrantMember(ctx context.Context, id, principal string, rung doors.Rung) error {
	granted, err := c.api.GrantMemberManagementV1ProjectsProjectIdMembersPutWithResponse(ctx, id,
		&doors.GrantMemberManagementV1ProjectsProjectIdMembersPutParams{},
		doors.GrantRequest{User: principal, Relation: rung})
	if err != nil {
		return fmt.Errorf("granting %q %s on project %q: %w", principal, rung, id, err)
	}

	return outcome(granted.JSON200 != nil, granted.HTTPResponse, granted.ApplicationproblemJSON400,
		granted.ApplicationproblemJSON503, granted.ApplicationproblemJSONDefault)
}

// RevokeMember takes back the grant of rung git made to user, the subject as Members answers it. The catalog leaves a
// grant made at a door, and refuses an administrator's whose removal would leave the project with none.
func (c *Client) RevokeMember(ctx context.Context, id, user string, rung doors.Rung) error {
	revoked, err := c.api.RevokeMemberManagementV1ProjectsProjectIdMembersDeleteWithResponse(ctx, id,
		&doors.RevokeMemberManagementV1ProjectsProjectIdMembersDeleteParams{},
		doors.GrantRequest{User: user, Relation: rung})
	if err != nil {
		return fmt.Errorf("revoking %q %s on project %q: %w", user, rung, id, err)
	}

	return outcome(revoked.JSON200 != nil, revoked.HTTPResponse, revoked.ApplicationproblemJSON400,
		revoked.ApplicationproblemJSON503, revoked.ApplicationproblemJSONDefault)
}

// ReleaseProject hands project id back to its doors, clearing git's mark; its data and grants stay.
func (c *Client) ReleaseProject(ctx context.Context, id string) error {
	released, err := c.api.ReleaseProjectManagementV1ProjectsProjectIdReleasePostWithResponse(ctx, id,
		&doors.ReleaseProjectManagementV1ProjectsProjectIdReleasePostParams{})
	if err != nil {
		return fmt.Errorf("releasing project %q: %w", id, err)
	}

	return outcome(released.JSON200 != nil, released.HTTPResponse, released.ApplicationproblemJSON400,
		released.ApplicationproblemJSON503, released.ApplicationproblemJSONDefault)
}

// DeleteProject deletes project id without force, so a protected or non-empty project is refused and stays.
func (c *Client) DeleteProject(ctx context.Context, id string) error {
	deleted, err := c.api.DeleteProjectManagementV1ProjectsProjectIdDeleteWithResponse(ctx, id,
		&doors.DeleteProjectManagementV1ProjectsProjectIdDeleteParams{})
	if err != nil {
		return fmt.Errorf("deleting project %q: %w", id, err)
	}

	return outcome(deleted.JSON200 != nil, deleted.HTTPResponse, deleted.ApplicationproblemJSON400,
		deleted.ApplicationproblemJSON503, deleted.ApplicationproblemJSONDefault)
}

// members are the grants of rung in a member list.
func members(listed *doors.MemberList, rung doors.Rung) []Member {
	held := make([]Member, 0, len(listed.Members))
	for _, m := range listed.Members {
		if m.Relation != rung {
			continue
		}

		held = append(held, Member{User: m.User, Git: m.ManagedBy == doors.MemberManagedByGit})
	}

	return held
}

// outcome is nil where the door answered its success, and otherwise what its refusal amounts to.
func outcome(succeeded bool, answer *http.Response, problems ...*doors.ProblemDetails) error {
	if succeeded {
		return nil
	}

	return refusal(answer, problems...)
}

// refusal is what the catalog's problem answer amounts to: ErrNotFound for a 404 the catalog's problem document
// answers, ErrUnavailable for an answer that says nothing about the request (a server failure, a shed request, a token
// it did not take), and otherwise the refusal of the request itself.
func refusal(answer *http.Response, problems ...*doors.ProblemDetails) error {
	if transient(answer.StatusCode) {
		return fmt.Errorf("%w: %s", ErrUnavailable, answer.Status)
	}

	problem := problemOf(problems)

	switch {
	case problem == nil:
		return fmt.Errorf("%w: %s", ErrUnexpectedAnswer, answer.Status)
	case answer.StatusCode == http.StatusNotFound:
		return ErrNotFound
	default:
		return &ProblemError{Status: answer.StatusCode, Type: problem.Type, Title: problem.Title, Detail: problem.Detail}
	}
}

// problemOf is the catalog's problem document among the answers a door parsed, or nil where none was one: every
// problem the catalog answers names its type.
func problemOf(problems []*doors.ProblemDetails) *doors.ProblemDetails {
	for _, p := range problems {
		if p != nil && p.Type != "" {
			return p
		}
	}

	return nil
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
