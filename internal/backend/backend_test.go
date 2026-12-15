package backend

import (
	"context"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"

	"github.com/preston-bernstein/resource-broker/internal/config"
	"github.com/preston-bernstein/resource-broker/internal/ollama"
)

// okHandler answers every request with 200 and no body.
func okHandler(w http.ResponseWriter, _ *http.Request) {
	w.WriteHeader(http.StatusOK)
}

// pathHandler answers 200 with body only for path, and an implicit 200 empty reply otherwise.
func pathHandler(path, body string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == path {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(body))
		}
	}
}

// newFactoryBackend builds a backend through New() for kind ("ollama" or "openai") against a mock upstream.
func newFactoryBackend(t *testing.T, kind string, upstream http.HandlerFunc) Backend {
	t.Helper()
	mock := httptest.NewServer(upstream)
	t.Cleanup(mock.Close)

	u, err := url.Parse(mock.URL)
	if err != nil {
		t.Fatalf("parse mock url: %v", err)
	}

	cfg := &config.Config{UpstreamBackend: kind}
	if kind == "ollama" {
		cfg.OllamaURL = u
	} else {
		cfg.UpstreamURL = u
	}

	be, err := New(cfg)
	if err != nil {
		t.Fatalf("New(%s) = %v, want nil error", kind, err)
	}
	return be
}

// TestNewOllamaBackendReturnsNonNil verifies that New() with a valid
// UPSTREAM_BACKEND=ollama config returns a non-nil Backend, non-nil concrete
// type, and nil error.
func TestNewOllamaBackendReturnsNonNil(t *testing.T) {
	be := newFactoryBackend(t, "ollama", okHandler)
	if be == nil {
		t.Fatal("New(ollama) = nil, want non-nil Backend")
	}

	// Verify concrete type is *ollamaBackend.
	ob, ok := be.(*ollamaBackend)
	if !ok {
		t.Fatalf("New(ollama) returned %T, want *ollamaBackend", be)
	}
	if ob == nil {
		t.Fatal("type assertion succeeded but ob is nil")
	}
}

// TestNewOpenAIBackendReturnsNonNil verifies that New() with a valid
// UPSTREAM_BACKEND=openai config returns a non-nil Backend, non-nil concrete
// type, and nil error.
func TestNewOpenAIBackendReturnsNonNil(t *testing.T) {
	be := newFactoryBackend(t, "openai", pathHandler("/v1/models", `{"data":[]}`))
	if be == nil {
		t.Fatal("New(openai) = nil, want non-nil Backend")
	}

	// Verify concrete type is *openaiBackend.
	oab, ok := be.(*openaiBackend)
	if !ok {
		t.Fatalf("New(openai) returned %T, want *openaiBackend", be)
	}
	if oab == nil {
		t.Fatal("type assertion succeeded but oab is nil")
	}
}

// TestOllamaBackendUnloaderNonNil verifies that the ollama backend's
// Unloader() returns a non-nil value (specifically *ollama.Client).
func TestOllamaBackendUnloaderNonNil(t *testing.T) {
	unloader := newFactoryBackend(t, "ollama", okHandler).Unloader()
	if unloader == nil {
		t.Fatal("ollama backend Unloader() = nil, want non-nil")
	}

	// Verify it's the expected type (*ollama.Client).
	if _, ok := unloader.(*ollama.Client); !ok {
		t.Errorf("ollama Unloader() = %T, want *ollama.Client", unloader)
	}
}

// TestOpenAIBackendUnloaderIsTrueNil verifies that the openai backend's
// Unloader() returns a direct, literal nil of the yield.Unloader interface
// type — not a typed-nil pointer. This is the critical regression test for
// the typed-nil safety requirement documented in plan.md.
func TestOpenAIBackendUnloaderIsTrueNil(t *testing.T) {
	unloader := newFactoryBackend(t, "openai", okHandler).Unloader()
	if unloader != nil {
		t.Fatalf("openai backend Unloader() = %#v, want a true nil interface value (typed-nil regression — see plan.md's Typed-nil safety note)", unloader)
	}
}

// TestNewInvalidBackendErrors verifies that New() gracefully errors
// (doesn't panic) when called with an invalid UpstreamBackend value.
// In production, config.Load() prevents this, but New() itself should also
// be defensive and error rather than panic.
func TestNewInvalidBackendErrors(t *testing.T) {
	cfg := &config.Config{
		UpstreamBackend: "bogus-backend",
	}

	be, err := New(cfg)
	if err == nil {
		t.Fatal("New(invalid) = nil error, want error")
	}
	if be != nil {
		t.Errorf("New(invalid) returned non-nil Backend = %#v, want nil", be)
	}

	// Verify error message is descriptive.
	if err.Error() != `backend: unknown UpstreamBackend "bogus-backend"` {
		t.Errorf("New(invalid) error message = %q, want descriptive error", err.Error())
	}
}

// TestBackendProxyReturnsHandler verifies that each backend's Proxy() method
// returns a non-nil http.Handler (the reverse proxy for ollama, the
// translating handler for openai).
func TestBackendProxyReturnsHandler(t *testing.T) {
	for _, kind := range []string{"ollama", "openai"} {
		t.Run(kind, func(t *testing.T) {
			if proxy := newFactoryBackend(t, kind, okHandler).Proxy(); proxy == nil {
				t.Fatalf("%s backend Proxy() = nil, want non-nil http.Handler", kind)
			}
		})
	}
}

// TestBackendReachableViaFactory verifies that each backend wired by the
// factory has a working Reachable() method (complementary to the detailed
// Reachable tests in ollama_backend_test.go and openai_backend_test.go, this
// confirms the factory wires it correctly).
func TestBackendReachableViaFactory(t *testing.T) {
	cases := map[string]http.HandlerFunc{
		"ollama": pathHandler("/api/ps", `{"models":[]}`),
		"openai": pathHandler("/v1/models", `{"data":[]}`),
	}
	for kind, upstream := range cases {
		t.Run(kind, func(t *testing.T) {
			be := newFactoryBackend(t, kind, upstream)
			if err := be.Reachable(context.Background()); err != nil {
				t.Errorf("%s Reachable() on live mock = %v, want nil", kind, err)
			}
		})
	}
}
