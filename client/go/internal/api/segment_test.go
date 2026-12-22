package api

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestSegmentKeepsAnIdToOnePathSegment(t *testing.T) {
	cases := map[string]string{
		"0b6c1f0e-1111-4222-8333-444455556666": "0b6c1f0e-1111-4222-8333-444455556666",
		"a/b":                                  "a%2Fb",
		"a?limit=1":                            "a%3Flimit=1",
		"..":                                   "%2E%2E",
		".":                                    "%2E",
		"../tokens":                            "..%2Ftokens",
		"a..b":                                 "a..b",
		"a#b":                                  "a%23b",
	}
	for in, want := range cases {
		if got, err := segment(in); got != want || err != nil {
			t.Errorf("segment(%q) = %q %v, want %q", in, got, err, want)
		}
	}
}

func TestAnEmptyIdIsRefusedBeforeAnythingIsSent(t *testing.T) {
	var mu sync.Mutex
	var seen []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seen = append(seen, r.Method+" "+r.RequestURI)
		mu.Unlock()
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()
	c := New(server.URL, "")
	ctx := context.Background()
	// an empty id would reach the list route (/api/v1/telemetry/) or a doubled slash
	// (/api/v1/devices//accept-counter), so every id route refuses it first, as the Python client does
	calls := map[string]func() error{
		"alert":          func() error { _, err := c.GetAlertRaw(ctx, ""); return err },
		"alert resolve":  func() error { _, err := c.ResolveAlert(ctx, ""); return err },
		"ticket":         func() error { _, err := c.GetTicketRaw(ctx, ""); return err },
		"window end":     func() error { _, err := c.EndWindow(ctx, "", time.Now()); return err },
		"accept-counter": func() error { _, err := c.AcceptCounter(ctx, ""); return err },
		"latest reading": func() error { _, err := c.LatestReadingRaw(ctx, ""); return err },
		"readings":       func() error { _, _, err := c.Readings(ctx, "", ReadingsOptions{Limit: 3}); return err },
	}
	for name, call := range calls {
		if err := call(); !errors.Is(err, errEmptyID) {
			t.Errorf("%s: %v, want the empty id refused", name, err)
		}
	}
	if len(seen) != 0 {
		t.Fatalf("requests went out: %v", seen)
	}
}

func TestTelemetryIdsAreEscapedOnTheWire(t *testing.T) {
	var mu sync.Mutex
	var seen []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seen = append(seen, r.RequestURI)
		mu.Unlock()
		if strings.HasSuffix(r.URL.Path, "/latest") {
			_, _ = w.Write([]byte(`{}`))
			return
		}
		_, _ = w.Write([]byte(`[]`))
	}))
	defer server.Close()
	c := New(server.URL, "")
	for _, id := range []string{"../a?x=1", ".."} {
		if _, err := c.LatestReadingRaw(context.Background(), id); err != nil {
			t.Fatal(err)
		}
		if _, _, err := c.Readings(context.Background(), id, ReadingsOptions{Limit: 3}); err != nil {
			t.Fatal(err)
		}
	}
	want := []string{
		"/api/v1/telemetry/..%2Fa%3Fx=1/latest",
		"/api/v1/telemetry/..%2Fa%3Fx=1?limit=3",
		"/api/v1/telemetry/%2E%2E/latest",
		"/api/v1/telemetry/%2E%2E?limit=3",
	}
	if strings.Join(seen, "\n") != strings.Join(want, "\n") {
		t.Fatalf("paths on the wire:\n%s\nwant:\n%s", strings.Join(seen, "\n"), strings.Join(want, "\n"))
	}
}

func TestOtherIdRoutesRefuseADotSegmentToo(t *testing.T) {
	var seen []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen = append(seen, r.RequestURI)
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()
	c := New(server.URL, "")
	_, _ = c.GetTicketRaw(context.Background(), "..")
	_, _ = c.GetAlertRaw(context.Background(), "..")
	for _, uri := range seen {
		if !strings.Contains(uri, "%2E%2E") {
			t.Fatalf("a dot segment went out unescaped: %s", uri)
		}
	}
	if len(seen) != 2 {
		t.Fatalf("requests: %v", seen)
	}
}

func TestWriteRoutesEscapeTheirIds(t *testing.T) {
	var mu sync.Mutex
	var seen []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seen = append(seen, r.Method+" "+r.RequestURI)
		mu.Unlock()
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()
	c := New(server.URL, "")
	ctx := context.Background()
	for _, id := range []string{"a/b?x=1", ".."} {
		if _, err := c.EndWindow(ctx, id, time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)); err != nil {
			t.Fatal(err)
		}
		if _, err := c.AcceptCounter(ctx, id); err != nil {
			t.Fatal(err)
		}
		if _, err := c.ResolveAlert(ctx, id); err != nil {
			t.Fatal(err)
		}
	}
	want := []string{
		"PATCH /api/v1/maintenance-windows/a%2Fb%3Fx=1",
		"POST /api/v1/devices/a%2Fb%3Fx=1/accept-counter",
		"POST /api/v1/alerts/a%2Fb%3Fx=1/resolve",
		"PATCH /api/v1/maintenance-windows/%2E%2E",
		"POST /api/v1/devices/%2E%2E/accept-counter",
		"POST /api/v1/alerts/%2E%2E/resolve",
	}
	if strings.Join(seen, "\n") != strings.Join(want, "\n") {
		t.Fatalf("requests:\n%s\nwant:\n%s", strings.Join(seen, "\n"), strings.Join(want, "\n"))
	}
}
