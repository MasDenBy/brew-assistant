package ollama

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func TestChatStreamParsesNDJSONAndRequestShape(t *testing.T) {
	var got map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/chat" {
			t.Errorf("path = %s", r.URL.Path)
		}
		body, _ := io.ReadAll(r.Body)
		if err := json.Unmarshal(body, &got); err != nil {
			t.Errorf("bad request json: %v", err)
		}
		w.Header().Set("Content-Type", "application/x-ndjson")
		lines := []string{
			`{"model":"m","message":{"role":"assistant","content":"","thinking":"hidden"},"done":false}`,
			`{"model":"m","message":{"role":"assistant","content":"Hello "},"done":false}`,
			`{"model":"m","message":{"role":"assistant","content":"world [1]."},"done":false}`,
			`{"model":"m","message":{"role":"assistant","content":""},"done":true}`,
		}
		for _, line := range lines {
			fmt.Fprintln(w, line)
		}
	}))
	defer srv.Close()

	c := New(srv.URL)
	var deltas []string
	full, err := c.ChatStream(context.Background(), ChatRequest{
		Model:    "qwen2.5:7b",
		Messages: []Message{{Role: "system", Content: "sys"}, {Role: "user", Content: "hi"}},
		Options:  ChatOptions{Temperature: 0.3, NumCtx: 16384},
		Think:    false,
	}, func(s string) error {
		deltas = append(deltas, s)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if full != "Hello world [1]." {
		t.Fatalf("full = %q", full)
	}
	if strings.Join(deltas, "") != full || len(deltas) != 2 {
		t.Fatalf("deltas = %v", deltas)
	}
	if got["model"] != "qwen2.5:7b" || got["stream"] != true || got["think"] != false {
		t.Fatalf("request shape: %v", got)
	}
	opts := got["options"].(map[string]any)
	if opts["temperature"] != 0.3 || opts["num_ctx"] != float64(16384) {
		t.Fatalf("options shape: %v", opts)
	}
	msgs := got["messages"].([]any)
	if len(msgs) != 2 {
		t.Fatalf("messages: %v", msgs)
	}
}

func TestChatStreamErrors(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Query().Get("mode") {
		case "http":
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"error":"model not found"}`))
		case "streamerr":
			fmt.Fprintln(w, `{"error":"boom"}`)
		default:
			fmt.Fprintln(w, `{"message":{"role":"assistant","content":"partial"},"done":false}`)
			fmt.Fprintln(w, `not json`)
		}
	}))
	defer srv.Close()
	c := New(srv.URL)

	_, err := c.ChatStream(context.Background(), ChatRequest{Model: "m", Messages: nil}, nil)
	if err == nil || !strings.Contains(err.Error(), "decode ollama stream line") {
		t.Fatalf("expected decode error, got %v", err)
	}
	// Error line in stream.
	// (same handler returns partial + bad JSON; cover explicit error via separate server)
	srvErr := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintln(w, `{"error":"boom"}`)
	}))
	defer srvErr.Close()
	if _, err := New(srvErr.URL).ChatStream(context.Background(), ChatRequest{Model: "m"}, nil); err == nil || !strings.Contains(err.Error(), "boom") {
		t.Fatalf("expected stream error, got %v", err)
	}

	srvHTTP := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, `{"error":"model not found"}`, http.StatusNotFound)
	}))
	defer srvHTTP.Close()
	_, err = New(srvHTTP.URL).ChatStream(context.Background(), ChatRequest{Model: "m"}, nil)
	var apiErr *APIError
	if !errors.As(err, &apiErr) || apiErr.StatusCode != 404 {
		t.Fatalf("expected APIError 404, got %v", err)
	}

	// Callback error stops the stream.
	srvCB := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintln(w, `{"message":{"role":"assistant","content":"one"},"done":false}`)
		fmt.Fprintln(w, `{"message":{"role":"assistant","content":"two"},"done":true}`)
	}))
	defer srvCB.Close()
	boom := errors.New("client gone")
	seen := 0
	_, err = New(srvCB.URL).ChatStream(context.Background(), ChatRequest{Model: "m"}, func(string) error {
		seen++
		return boom
	})
	if !errors.Is(err, boom) || seen != 1 {
		t.Fatalf("callback error not propagated: %v seen=%d", err, seen)
	}
}

func TestEmbedAndTags(t *testing.T) {
	var embedReq map[string]any
	var tagsCalls int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/embed":
			body, _ := io.ReadAll(r.Body)
			_ = json.Unmarshal(body, &embedReq)
			_, _ = w.Write([]byte(`{"model":"embed","embeddings":[[0.1,0.2],[0.3,0.4]]}`))
		case "/api/tags":
			atomic.AddInt32(&tagsCalls, 1)
			_, _ = w.Write([]byte(`{"models":[{"name":"qwen2.5:7b"},{"name":"llama3.2:latest"}]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	c := New(srv.URL)
	vecs, err := c.Embed(context.Background(), "embed", []string{"a", "b"})
	if err != nil {
		t.Fatal(err)
	}
	if len(vecs) != 2 || len(vecs[0]) != 2 || vecs[1][1] != 0.4 {
		t.Fatalf("vectors = %v", vecs)
	}
	if embedReq["model"] != "embed" {
		t.Fatalf("embed request = %v", embedReq)
	}
	inputs := embedReq["input"].([]any)
	if len(inputs) != 2 || inputs[0] != "a" {
		t.Fatalf("embed inputs = %v", inputs)
	}
	names, err := c.Tags(context.Background())
	if err != nil || len(names) != 2 || names[0] != "qwen2.5:7b" {
		t.Fatalf("tags = %v err=%v", names, err)
	}
	if _, err := c.Embed(context.Background(), "embed", nil); err != nil {
		t.Fatalf("empty embed inputs: %v", err)
	}
}
