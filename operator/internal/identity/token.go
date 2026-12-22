// Package identity presents the pod's projected ServiceAccount tokens, the operator's only credentials.
package identity

import (
	"errors"
	"fmt"
	"net/http"
	"os"
	"strings"
)

// ErrNoTokenFile is returned by Transport for an empty path.
var ErrNoTokenFile = errors.New("no projected token file is named")

// ErrEmptyToken is returned for a request whose token file is empty.
var ErrEmptyToken = errors.New("the projected token file is empty")

// Transport presents the token in path as a bearer on every request it carries to next (nil is the default
// transport). It reads the file on each request, because the kubelet replaces it before the token expires, and fails
// the request when the file holds no token, so none is sent as anonymous.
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

// RoundTrip closes the request's body also where it sends nothing, as http.RoundTripper requires.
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

func closeBody(r *http.Request) {
	if r.Body != nil {
		_ = r.Body.Close()
	}
}
