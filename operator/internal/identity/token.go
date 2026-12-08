// Package identity presents the pod's projected ServiceAccount token: the operator's only credential, for the catalog's
// doors and for the telemetry gateway alike, each with its own audience and file.
package identity

import (
	"errors"
	"fmt"
	"net/http"
	"os"
	"strings"
)

// ErrNoTokenFile is a transport built with no token to present.
var ErrNoTokenFile = errors.New("no projected token file is named")

// ErrEmptyToken is a projected token file holding no token.
var ErrEmptyToken = errors.New("the projected token file is empty")

// Transport presents the token in path as a bearer on every request it carries to next (nil is the default
// transport). It reads the file on each request, because the kubelet replaces it before the token expires, and sends
// nothing when the file cannot be read: a request answered as anonymous is one this pod never meant to make.
func Transport(path string, next http.RoundTripper) (http.RoundTripper, error) {
	if path == "" {
		return nil, ErrNoTokenFile
	}

	if next == nil {
		next = http.DefaultTransport
	}

	return &projectedToken{path: path, next: next}, nil
}

type projectedToken struct {
	path string
	next http.RoundTripper
}

// RoundTrip closes the request's body on each path that sends nothing, as http.RoundTripper requires of every return.
func (t *projectedToken) RoundTrip(r *http.Request) (*http.Response, error) {
	raw, err := os.ReadFile(t.path)
	if err != nil {
		closeBody(r)

		return nil, fmt.Errorf("reading the projected token: %w", err)
	}

	token := strings.TrimSpace(string(raw))
	if token == "" {
		closeBody(r)

		return nil, fmt.Errorf("%w: %s", ErrEmptyToken, t.path)
	}

	signed := r.Clone(r.Context())
	signed.Header.Set("Authorization", "Bearer "+token)

	return t.next.RoundTrip(signed)
}

// closeBody closes a request body the transport will not send; a close error says nothing the caller can act on.
func closeBody(r *http.Request) {
	if r.Body != nil {
		_ = r.Body.Close()
	}
}
