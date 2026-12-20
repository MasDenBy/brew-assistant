package api_test

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/fstest"
	"time"

	"brew-assistant/server/internal/api"
	"brew-assistant/server/internal/chats"
	"brew-assistant/server/internal/config"
	"brew-assistant/server/internal/knowledge"
	"brew-assistant/server/internal/ollama"
	"brew-assistant/server/internal/rag"
)

type fakeChatReq struct {
	Model    string           `json:"model"`
	Messages []ollama.Message `json:"messages"`
	Stream   bool             `json:"stream"`
	Think    *bool            `json:"think"`
	Options  struct {
		Temperature float64 `json:"temperature"`
		NumCtx      int     `json:"num_ctx"`
	} `json:"options"`
}

type fakeOllama struct {
	mu          sync.Mutex
	chatReqs    []fakeChatReq
	embedReqs   []string
	attempts    map[string]int
	slowCancel  atomic.Bool
	slowStarted chan struct{}
	slowOnce    sync.Once
}

func newFakeOllama() *fakeOllama {
	return &fakeOllama{attempts: map[string]int{}, slowStarted: make(chan struct{})}
}

func fakeVector(input string) []float32 {
	lower := strings.ToLower(input)
	switch {
	case strings.Contains(lower, "citra"):
		return []float32{0, 1, 0, 0}
	case strings.Contains(lower, "cascade") || strings.Contains(lower, "centennial"):
		return []float32{1, 0, 0, 0}
	default:
		return []float32{0, 0, 0, 1}
	}
}

func (f *fakeOllama) chatCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.chatReqs)
}

func (f *fakeOllama) lastChat() fakeChatReq {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.chatReqs[len(f.chatReqs)-1]
}

func (f *fakeOllama) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	switch r.URL.Path {
	case "/api/tags":
		_, _ = w.Write([]byte(`{"models":[{"name":"test-model"},{"name":"other-model"},{"name":"unlisted:1"}]}`))
	case "/api/embed":
		var req struct {
			Model string   `json:"model"`
			Input []string `json:"input"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		f.mu.Lock()
		f.embedReqs = append(f.embedReqs, req.Input...)
		f.mu.Unlock()
		vecs := make([][]float32, len(req.Input))
		for i, in := range req.Input {
			vecs[i] = fakeVector(in)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"model": req.Model, "embeddings": vecs})
	case "/api/chat":
		var req fakeChatReq
		_ = json.NewDecoder(r.Body).Decode(&req)
		f.mu.Lock()
		f.chatReqs = append(f.chatReqs, req)
		lastUser := ""
		for i := len(req.Messages) - 1; i >= 0; i-- {
			if req.Messages[i].Role == "user" {
				lastUser = req.Messages[i].Content
				break
			}
		}
		key := "default"
		switch {
		case strings.Contains(lastUser, "FAILONCE"):
			key = "FAILONCE"
		case strings.Contains(lastUser, "SLOW"):
			key = "SLOW"
		case strings.Contains(lastUser, "REFUSE"):
			key = "REFUSE"
		case strings.Contains(lastUser, "EMPTY"):
			key = "EMPTY"
		}
		f.attempts[key]++
		attempt := f.attempts[key]
		f.mu.Unlock()

		switch key {
		case "FAILONCE":
			if attempt == 1 {
				w.Header().Set("Content-Type", "application/x-ndjson")
				fmt.Fprintln(w, `{"error":"simulated failure"}`)
				return
			}
		case "SLOW":
			if attempt == 1 {
				w.Header().Set("Content-Type", "application/x-ndjson")
				w.WriteHeader(http.StatusOK)
				if fl, ok := w.(http.Flusher); ok {
					fl.Flush()
				}
				f.slowOnce.Do(func() { close(f.slowStarted) })
				<-r.Context().Done()
				f.slowCancel.Store(true)
				return
			}
		}
		w.Header().Set("Content-Type", "application/x-ndjson")
		fl, _ := w.(http.Flusher)
		writeChunk := func(line string) {
			fmt.Fprintln(w, line)
			if fl != nil {
				fl.Flush()
			}
		}
		switch key {
		case "REFUSE":
			writeChunk(`{"message":{"role":"assistant","content":"I don't have that information. [1]"},"done":false}`)
		case "EMPTY":
			writeChunk(`{"message":{"role":"assistant","content":"","thinking":"hidden reasoning"},"done":false}`)
		default:
			writeChunk(`{"message":{"role":"assistant","content":"Cascade "},"done":false}`)
			writeChunk(`{"message":{"role":"assistant","content":"can be replaced with Centennial [1] [2]."},"done":false}`)
		}
		writeChunk(`{"message":{"role":"assistant","content":""},"done":true}`)
	default:
		http.NotFound(w, r)
	}
}

type testEnv struct {
	t       *testing.T
	cfg     *config.Config
	fake    *fakeOllama
	fakeSrv *httptest.Server
	chatDB  string
	knowDB  string
	apiSrv  *httptest.Server
	chatSt  *chats.Store
	know    *knowledge.Store
	baseURL string
}

type envOptions struct {
	skipIngest bool
}

func newTestEnv(t *testing.T, opts envOptions) *testEnv {
	t.Helper()
	dir := t.TempDir()
	dataDir := filepath.Join(dir, "data")
	fixtures := map[string]string{
		"ingredients/hop-cascade.md": "# Cascade Hops\n\nCascade is citrusy and floral. Centennial is a close substitute.",
		"ingredients/hop-citra.md":   "# Citra Hops\n\nCitra is tropical and fruity.",
		"tables/substitutions.csv":   "name,substitute,type\nCascade,Centennial,hop\n",
	}
	for rel, content := range fixtures {
		p := filepath.Join(dataDir, rel)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	fake := newFakeOllama()
	fakeSrv := httptest.NewServer(fake)
	cfgYAML := fmt.Sprintf(`model: test-model
models:
  test-model: {num_ctx: 4096}
  other-model: {temperature: 0.7, num_ctx: 2048}
  unlisted-candidate: {}
temperature: 0.3
top_k: 3
num_ctx: 4096
max_history_turns: 10
response_token_ratio: 0.10
data_dirs: [data]
knowledge_db: data/knowledge.db
chat_db: data/chats.db
knowledge:
  embedding_model: test-embed
  embedding_dimensions: 4
  generation_id: "test-gen-1"
  batch_size: 2
ollama_url: %s
server:
  addr: 127.0.0.1:0
`, fakeSrv.URL)
	cfgPath := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(cfgPath, []byte(cfgYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(cfgPath)
	if err != nil {
		t.Fatal(err)
	}
	chatStore, err := chats.Open(cfg.ChatDB)
	if err != nil {
		t.Fatal(err)
	}
	meta := knowledge.Meta{
		EmbeddingModel: cfg.Knowledge.EmbeddingModel,
		Dimensions:     cfg.Knowledge.EmbeddingDimensions,
		GenerationID:   cfg.Knowledge.GenerationID,
	}
	know, err := knowledge.Open(cfg.KnowledgeDB, meta)
	if err != nil {
		t.Fatal(err)
	}
	oc := ollama.New(cfg.OllamaURL)
	engine := &rag.Engine{Cfg: cfg, Ollama: oc, Knowledge: know}
	webFS := fstest.MapFS{
		"index.html":  {Data: []byte("<!doctype html><div id=root>Brew</div>")},
		"assets/a.js": {Data: []byte("console.log('brew')")},
	}
	logger := log.New(io.Discard, "", 0)
	srv := api.New(cfg, chatStore, know, oc, engine, webFS, logger)
	apiSrv := httptest.NewServer(srv.Handler())
	env := &testEnv{
		t: t, cfg: cfg, fake: fake, fakeSrv: fakeSrv,
		chatDB: cfg.ChatDB, knowDB: cfg.KnowledgeDB,
		apiSrv: apiSrv, chatSt: chatStore, know: know, baseURL: apiSrv.URL,
	}
	if !opts.skipIngest {
		if _, err := knowledge.Ingest(context.Background(), know, oc, meta, cfg.DataDirs, cfg.Knowledge.BatchSize, nil); err != nil {
			t.Fatalf("initial ingest: %v", err)
		}
	}
	t.Cleanup(func() {
		apiSrv.Close()
		chatStore.Close()
		know.Close()
		fakeSrv.Close()
	})
	return env
}

type sseEvent struct {
	Name string
	Data map[string]any
}

type sseReader struct {
	scanner *bufio.Scanner
}

func newSSEReader(r io.Reader) *sseReader {
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 0, 64*1024), 2*1024*1024)
	return &sseReader{scanner: sc}
}

func (r *sseReader) Next() (sseEvent, error) {
	event := ""
	var dataLines []string
	for r.scanner.Scan() {
		line := strings.TrimSuffix(r.scanner.Text(), "\r")
		if line == "" {
			if event == "" && len(dataLines) == 0 {
				continue
			}
			raw := strings.Join(dataLines, "\n")
			var data map[string]any
			if raw != "" {
				if err := json.Unmarshal([]byte(raw), &data); err != nil {
					return sseEvent{}, fmt.Errorf("decode SSE data %q: %w", raw, err)
				}
			}
			return sseEvent{Name: event, Data: data}, nil
		}
		if strings.HasPrefix(line, "event:") {
			event = strings.TrimSpace(strings.TrimPrefix(line, "event:"))
		} else if strings.HasPrefix(line, "data:") {
			dataLines = append(dataLines, strings.TrimSpace(strings.TrimPrefix(line, "data:")))
		}
	}
	if err := r.scanner.Err(); err != nil {
		return sseEvent{}, err
	}
	return sseEvent{}, io.EOF
}

func (e *testEnv) postChat(ctx context.Context, body map[string]any) (*http.Response, error) {
	raw, err := json.Marshal(body)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, e.baseURL+"/api/chat", bytes.NewReader(raw))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	return http.DefaultClient.Do(req)
}

func (e *testEnv) chat(body map[string]any) ([]sseEvent, int) {
	e.t.Helper()
	resp, err := e.postChat(context.Background(), body)
	if err != nil {
		e.t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		data, _ := io.ReadAll(resp.Body)
		e.t.Fatalf("chat status %d: %s", resp.StatusCode, data)
	}
	if ct := resp.Header.Get("Content-Type"); !strings.HasPrefix(ct, "text/event-stream") {
		e.t.Fatalf("content type = %q", ct)
	}
	var events []sseEvent
	r := newSSEReader(resp.Body)
	for {
		ev, err := r.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			e.t.Fatal(err)
		}
		events = append(events, ev)
	}
	return events, resp.StatusCode
}

func (e *testEnv) doJSON(method, path string, body any, headers map[string]string) (*http.Response, map[string]any) {
	e.t.Helper()
	var rd io.Reader
	if body != nil {
		raw, _ := json.Marshal(body)
		rd = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, e.baseURL+path, rd)
	if err != nil {
		e.t.Fatal(err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		e.t.Fatal(err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	var obj map[string]any
	if len(data) > 0 {
		_ = json.Unmarshal(data, &obj)
	}
	return resp, obj
}

func eventNames(events []sseEvent) []string {
	names := make([]string, len(events))
	for i, ev := range events {
		names[i] = ev.Name
	}
	return names
}

func TestBootstrap(t *testing.T) {
	env := newTestEnv(t, envOptions{})
	resp, obj := env.doJSON(http.MethodGet, "/api/bootstrap", nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status %d", resp.StatusCode)
	}
	if obj["default_model"] != "test-model" || obj["top_k"] != float64(3) || obj["temperature"] != 0.3 {
		t.Fatalf("bootstrap basics: %v", obj)
	}
	if obj["ollama_reachable"] != true {
		t.Fatalf("ollama not reachable: %v", obj["ollama_reachable"])
	}
	models := obj["models"].([]any)
	names := make([]string, len(models))
	installed := map[string]bool{}
	for i, m := range models {
		mm := m.(map[string]any)
		names[i] = mm["name"].(string)
		installed[mm["name"].(string)] = mm["installed"].(bool)
	}
	// Order: installed candidates in config order (test-model, other-model),
	// unpulled candidate, then other installed; default present.
	wantNames := []string{"test-model", "other-model", "unlisted-candidate", "unlisted:1"}
	if strings.Join(names, ",") != strings.Join(wantNames, ",") {
		t.Fatalf("model order = %v, want %v", names, wantNames)
	}
	if !installed["test-model"] || !installed["other-model"] || installed["unlisted-candidate"] || !installed["unlisted:1"] {
		t.Fatalf("installed flags = %v", installed)
	}
	kh := obj["knowledge"].(map[string]any)
	if kh["ready"] != true || kh["embedding_model"] != "test-embed" || kh["dimensions"] != float64(4) || kh["generation_id"] != "test-gen-1" {
		t.Fatalf("knowledge status = %v", kh)
	}
	if kh["chunk_count"] != float64(3) {
		t.Fatalf("chunk count = %v", kh["chunk_count"])
	}
	scopes := obj["scopes"].([]any)
	if len(scopes) != 1 || scopes[0].(map[string]any)["type"] != "hop" || scopes[0].(map[string]any)["count"] != float64(3) {
		t.Fatalf("scopes = %v", scopes)
	}
	features := obj["features"].(map[string]any)
	if features["personal"] != false || features["import"] != false || features["tools"] != false {
		t.Fatalf("features = %v", features)
	}
}

func TestChatStreamPersistsReplaysAndRestarts(t *testing.T) {
	env := newTestEnv(t, envOptions{})
	events, _ := env.chat(map[string]any{
		"client_turn_id": "turn-1",
		"question":       "Can I substitute Cascade hops?",
	})
	names := eventNames(events)
	if len(names) < 5 || names[0] != "start" || names[1] != "sources" || names[len(names)-1] != "done" {
		t.Fatalf("event order = %v", names)
	}
	for _, n := range names[2 : len(names)-1] {
		if n != "delta" {
			t.Fatalf("unexpected event %q in %v", n, names)
		}
	}
	start := events[0].Data
	if start["replayed"] != false || start["conversation_id"] == nil || start["user_message_id"] == nil || start["assistant_turn_id"] != "turn-1#1" {
		t.Fatalf("start event = %v", start)
	}
	sourcesEvent := events[1].Data
	if sourcesEvent["revision"] != float64(1) {
		t.Fatalf("sources revision = %v", sourcesEvent["revision"])
	}
	sources := sourcesEvent["sources"].([]any)
	if len(sources) != 3 {
		t.Fatalf("sources len = %d", len(sources))
	}
	firstSource := sources[0].(map[string]any)
	if firstSource["source"] != "ingredients/hop-cascade.md" || firstSource["guideline"] != nil {
		t.Fatalf("top source = %v", firstSource)
	}
	var streamed strings.Builder
	for _, ev := range events {
		if ev.Name == "delta" {
			streamed.WriteString(ev.Data["text"].(string))
		}
	}
	if streamed.String() != "Cascade can be replaced with Centennial [1] [2]." {
		t.Fatalf("streamed text = %q", streamed.String())
	}
	done := events[len(events)-1].Data
	conv := done["conversation"].(map[string]any)
	convID := int64(conv["id"].(float64))
	if conv["title"] != "Can I substitute Cascade hops?" {
		t.Fatalf("conversation title = %v", conv["title"])
	}
	msg := done["message"].(map[string]any)
	if msg["role"] != "assistant" || msg["content"] != "Cascade can be replaced with Centennial [1, 2]." {
		t.Fatalf("done message = %v", msg)
	}
	if msg["model"] != "test-model" || msg["temperature"] != 0.3 || msg["refused"] != false {
		t.Fatalf("done metadata = %v", msg)
	}
	if msg["sources"] == nil || len(msg["sources"].([]any)) != 3 {
		t.Fatalf("done sources = %v", msg["sources"])
	}
	if _, ok := msg["applied_changes"].([]any); !ok {
		t.Fatalf("applied_changes missing: %v", msg["applied_changes"])
	}
	if _, ok := msg["scope"].([]any); !ok {
		t.Fatalf("scope missing: %v", msg["scope"])
	}
	session := done["session"].(map[string]any)
	if session["tools_degraded"] != false {
		t.Fatalf("session = %v", session)
	}

	// The Ollama generation request: model settings, system prompt and
	// retrieval query prefix all match the Python contract.
	chatReq := env.fake.lastChat()
	if chatReq.Model != "test-model" || chatReq.Options.Temperature != 0.3 || chatReq.Options.NumCtx != 4096 {
		t.Fatalf("ollama request = %+v", chatReq)
	}
	if chatReq.Think == nil || *chatReq.Think != false || !chatReq.Stream {
		t.Fatalf("ollama think/stream = %+v", chatReq)
	}
	if len(chatReq.Messages) != 2 || chatReq.Messages[0].Role != "system" || chatReq.Messages[0].Content != rag.SystemPrompt {
		t.Fatalf("ollama system message mismatch: %+v", chatReq.Messages)
	}
	if chatReq.Messages[1].Role != "user" || !strings.Contains(chatReq.Messages[1].Content, "Question: Can I substitute Cascade hops?") {
		t.Fatalf("ollama human message = %+v", chatReq.Messages[1])
	}
	env.fake.mu.Lock()
	embedInputs := append([]string(nil), env.fake.embedReqs...)
	env.fake.mu.Unlock()
	foundQueryPrefix := false
	for _, in := range embedInputs {
		if in == "Instruct: Given a brewing question, retrieve relevant brewing documents that answer the question\nQuery: Can I substitute Cascade hops?" {
			foundQueryPrefix = true
		}
	}
	if !foundQueryPrefix {
		t.Fatalf("query embedding prefix missing: %v", embedInputs)
	}

	// List + fetch.
	resp, listObj := env.doJSON(http.MethodGet, "/api/chats", nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("list status %d", resp.StatusCode)
	}
	convs := listObj["conversations"].([]any)
	if len(convs) != 1 || convs[0].(map[string]any)["title"] != "Can I substitute Cascade hops?" {
		t.Fatalf("conversation list = %v", convs)
	}
	resp, chatObj := env.doJSON(http.MethodGet, fmt.Sprintf("/api/chats/%d", convID), nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("get status %d", resp.StatusCode)
	}
	msgs := chatObj["messages"].([]any)
	if len(msgs) != 2 {
		t.Fatalf("stored messages = %d", len(msgs))
	}
	if msgs[0].(map[string]any)["role"] != "user" || msgs[0].(map[string]any)["content"] != "Can I substitute Cascade hops?" {
		t.Fatalf("stored user msg = %v", msgs[0])
	}
	assistant := msgs[1].(map[string]any)
	if assistant["content"] != msg["content"] || assistant["model"] != "test-model" || assistant["refused"] != false {
		t.Fatalf("stored assistant msg = %v", assistant)
	}
	if len(assistant["sources"].([]any)) != 3 {
		t.Fatalf("stored assistant sources = %v", assistant["sources"])
	}

	// Replay with same client_turn_id: start(replayed) + done, no new LLM
	// call, no new rows.
	chatCallsBefore := env.fake.chatCount()
	replayEvents, _ := env.chat(map[string]any{
		"client_turn_id":  "turn-1",
		"conversation_id": convID,
		"question":        "Can I substitute Cascade hops?",
	})
	if names := eventNames(replayEvents); strings.Join(names, ",") != "start,done" {
		t.Fatalf("replay events = %v", names)
	}
	if replayEvents[0].Data["replayed"] != true {
		t.Fatalf("replay start = %v", replayEvents[0].Data)
	}
	replayMsg := replayEvents[1].Data["message"].(map[string]any)
	if replayMsg["content"] != msg["content"] || replayMsg["id"] != msg["id"] {
		t.Fatalf("replay message differs: %v vs %v", replayMsg, msg)
	}
	if env.fake.chatCount() != chatCallsBefore {
		t.Fatalf("replay called Ollama")
	}
	_, chatObj = env.doJSON(http.MethodGet, fmt.Sprintf("/api/chats/%d", convID), nil, nil)
	if len(chatObj["messages"].([]any)) != 2 {
		t.Fatal("replay created new messages")
	}

	// Same client_turn_id with a different question -> 409 conflict.
	body := map[string]any{"client_turn_id": "turn-1", "question": "Different question"}
	resp, errObj := env.doJSON(http.MethodPost, "/api/chat", body, nil)
	if resp.StatusCode != http.StatusConflict || errObj["code"] != "idempotency_conflict" {
		t.Fatalf("conflict: %d %v", resp.StatusCode, errObj)
	}

	// Second turn in the same conversation passes prior history to Ollama.
	events2, _ := env.chat(map[string]any{
		"client_turn_id":  "turn-2",
		"conversation_id": convID,
		"question":        "How do I use Cascade hops?",
	})
	if events2[len(events2)-1].Name != "done" {
		t.Fatalf("second turn events = %v", eventNames(events2))
	}
	secondReq := env.fake.lastChat()
	if len(secondReq.Messages) != 4 {
		t.Fatalf("second turn messages = %d: %+v", len(secondReq.Messages), secondReq.Messages)
	}
	if secondReq.Messages[1].Role != "user" || secondReq.Messages[2].Role != "assistant" || secondReq.Messages[2].Content != "Cascade can be replaced with Centennial [1, 2]." {
		t.Fatalf("history not passed: %+v", secondReq.Messages)
	}

	// Restart: reopen the same databases and confirm history persists.
	env.apiSrv.Close()
	env.chatSt.Close()
	env.know.Close()
	reopenedChats, err := chats.Open(env.chatDB)
	if err != nil {
		t.Fatal(err)
	}
	reopenedKnow, err := knowledge.Open(env.knowDB, knowledge.Meta{EmbeddingModel: "test-embed", Dimensions: 4, GenerationID: "test-gen-1"})
	if err != nil {
		t.Fatal(err)
	}
	defer reopenedChats.Close()
	defer reopenedKnow.Close()
	oc := ollama.New(env.cfg.OllamaURL)
	engine := &rag.Engine{Cfg: env.cfg, Ollama: oc, Knowledge: reopenedKnow}
	srv := api.New(env.cfg, reopenedChats, reopenedKnow, oc, engine,
		fstest.MapFS{"index.html": {Data: []byte("ok")}}, log.New(io.Discard, "", 0))
	restarted := httptest.NewServer(srv.Handler())
	defer restarted.Close()
	resp, err = http.Get(restarted.URL + fmt.Sprintf("/api/chats/%d", convID))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var restartedObj map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&restartedObj)
	if len(restartedObj["messages"].([]any)) != 4 {
		t.Fatalf("restart lost messages: %v", restartedObj["messages"])
	}
}

func TestChatValidationAndSecurity(t *testing.T) {
	env := newTestEnv(t, envOptions{})
	resp, obj := env.doJSON(http.MethodPost, "/api/chat", map[string]any{"question": "x"}, nil)
	if resp.StatusCode != http.StatusBadRequest || obj["code"] != "invalid_client_turn_id" {
		t.Fatalf("missing id: %d %v", resp.StatusCode, obj)
	}
	resp, obj = env.doJSON(http.MethodPost, "/api/chat", map[string]any{"client_turn_id": strings.Repeat("a", 129), "question": "x"}, nil)
	if resp.StatusCode != http.StatusBadRequest || obj["code"] != "invalid_client_turn_id" {
		t.Fatalf("overlong id: %d %v", resp.StatusCode, obj)
	}
	resp, obj = env.doJSON(http.MethodPost, "/api/chat", map[string]any{"client_turn_id": "has space", "question": "x"}, nil)
	if resp.StatusCode != http.StatusBadRequest || obj["code"] != "invalid_client_turn_id" {
		t.Fatalf("space id: %d %v", resp.StatusCode, obj)
	}
	resp, obj = env.doJSON(http.MethodPost, "/api/chat", map[string]any{"client_turn_id": "t1", "question": "   "}, nil)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("empty question: %d %v", resp.StatusCode, obj)
	}
	resp, obj = env.doJSON(http.MethodPost, "/api/chat", map[string]any{"client_turn_id": "t1", "question": "x", "temperature": 2.0}, nil)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("bad temperature: %d %v", resp.StatusCode, obj)
	}
	resp, obj = env.doJSON(http.MethodPost, "/api/chat", map[string]any{"client_turn_id": "t1", "question": "x", "top_k": 0}, nil)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("bad top_k: %d %v", resp.StatusCode, obj)
	}
	resp, obj = env.doJSON(http.MethodPost, "/api/chat", map[string]any{"client_turn_id": "t1", "conversation_id": 9999, "question": "x"}, nil)
	if resp.StatusCode != http.StatusNotFound || obj["code"] != "conversation_not_found" {
		t.Fatalf("unknown conversation: %d %v", resp.StatusCode, obj)
	}
	// Cross-origin state-changing requests are rejected.
	resp, obj = env.doJSON(http.MethodPost, "/api/chat", map[string]any{"client_turn_id": "t1", "question": "x"}, map[string]string{"Origin": "http://evil.example"})
	if resp.StatusCode != http.StatusForbidden || obj["code"] != "cross_origin_forbidden" {
		t.Fatalf("cross-origin POST: %d %v", resp.StatusCode, obj)
	}
	if resp.Header.Get("Access-Control-Allow-Origin") != "" {
		t.Fatal("CORS header should not be set")
	}
	// Same-origin POST with matching Origin passes validation (fails later on
	// empty question, proving it got past the origin check).
	resp, _ = env.doJSON(http.MethodPost, "/api/chat", map[string]any{"client_turn_id": "t1", "question": ""}, map[string]string{"Origin": env.baseURL})
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("same-origin POST should pass middleware, got %d", resp.StatusCode)
	}
	// Invalid JSON.
	resp, _ = env.doJSON(http.MethodPost, "/api/chat", nil, nil)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("empty body status %d", resp.StatusCode)
	}
	// Explicit override settings are stored.
	events, _ := env.chat(map[string]any{
		"client_turn_id": "override", "question": "Can I substitute Cascade hops?",
		"model": "other-model", "temperature": 0.0, "top_k": 1, "scope": []string{"hop"},
	})
	done := events[len(events)-1].Data
	msg := done["message"].(map[string]any)
	if msg["model"] != "other-model" || msg["temperature"] != 0.0 {
		t.Fatalf("overrides not stored: %v", msg)
	}
	if req := env.fake.lastChat(); req.Model != "other-model" || req.Options.NumCtx != 2048 || req.Options.Temperature != 0.0 {
		t.Fatalf("overrides not sent to ollama: %+v", req)
	}
	if sources := events[1].Data["sources"].([]any); len(sources) != 1 {
		t.Fatalf("top_k=1 scope=hop returned %d sources", len(sources))
	}
	if scope := msg["scope"].([]any); len(scope) != 1 || scope[0] != "hop" {
		t.Fatalf("stored scope = %v", msg["scope"])
	}
}

func TestTurnBusyCancelAndReclaim(t *testing.T) {
	env := newTestEnv(t, envOptions{})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp, err := env.postChat(ctx, map[string]any{
		"client_turn_id": "slow-1",
		"question":       "SLOW question about Cascade hops",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		data, _ := io.ReadAll(resp.Body)
		t.Fatalf("slow status %d: %s", resp.StatusCode, data)
	}
	reader := newSSEReader(resp.Body)
	ev1, err := reader.Next()
	if err != nil || ev1.Name != "start" {
		t.Fatalf("first event = %+v err=%v", ev1, err)
	}
	convID := int64(ev1.Data["conversation_id"].(float64))
	ev2, err := reader.Next()
	if err != nil || ev2.Name != "sources" {
		t.Fatalf("second event = %+v err=%v", ev2, err)
	}
	select {
	case <-env.fake.slowStarted:
	case <-time.After(3 * time.Second):
		t.Fatal("fake Ollama never received slow chat request")
	}
	// Same turn id while running -> turn_in_progress.
	r, o := env.doJSON(http.MethodPost, "/api/chat", map[string]any{
		"client_turn_id": "slow-1", "conversation_id": convID, "question": "SLOW question about Cascade hops",
	}, nil)
	if r.StatusCode != http.StatusConflict || o["code"] != "turn_in_progress" {
		t.Fatalf("same running turn = %d %v", r.StatusCode, o)
	}
	// New turn id in same conversation -> conversation_busy.
	r, o = env.doJSON(http.MethodPost, "/api/chat", map[string]any{
		"client_turn_id": "other-turn", "conversation_id": convID, "question": "Another Cascade question",
	}, nil)
	if r.StatusCode != http.StatusConflict || o["code"] != "conversation_busy" {
		t.Fatalf("busy conversation = %d %v", r.StatusCode, o)
	}
	// Cancel the client request: Ollama request must be canceled and the turn
	// marked cancelled, storing no partial assistant message.
	cancel()
	deadline := time.Now().Add(3 * time.Second)
	for {
		turn, ok, err := env.chatSt.GetTurn("slow-1")
		if err != nil {
			t.Fatal(err)
		}
		if ok && turn.Status == "cancelled" {
			if turn.ErrorCode == nil || *turn.ErrorCode != "client_disconnected" {
				t.Fatalf("cancel error_code = %v", turn.ErrorCode)
			}
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("turn not cancelled: %+v", turn)
		}
		time.Sleep(20 * time.Millisecond)
	}
	select {
	case <-func() chan struct{} {
		ch := make(chan struct{})
		go func() {
			for !env.fake.slowCancel.Load() {
				time.Sleep(10 * time.Millisecond)
			}
			close(ch)
		}()
		return ch
	}():
	case <-time.After(3 * time.Second):
		t.Fatal("fake Ollama request was not canceled")
	}
	msgs, _ := env.chatSt.GetMessages(convID)
	if len(msgs) != 1 || msgs[0].Role != "user" {
		t.Fatalf("cancelled turn stored partial: %+v", msgs)
	}
	// Retry same client_turn_id: reclaim attempt 2 (fake succeeds now), reuse
	// the existing user message.
	events, _ := env.chat(map[string]any{
		"client_turn_id": "slow-1", "conversation_id": convID,
		"question": "SLOW question about Cascade hops",
	})
	if events[0].Data["assistant_turn_id"] != "slow-1#2" {
		t.Fatalf("retry assistant_turn_id = %v", events[0].Data["assistant_turn_id"])
	}
	if events[len(events)-1].Name != "done" {
		t.Fatalf("retry events = %v", eventNames(events))
	}
	msgs, _ = env.chatSt.GetMessages(convID)
	if len(msgs) != 2 {
		t.Fatalf("retry duplicated user message: %d", len(msgs))
	}
	turn, _, _ := env.chatSt.GetTurn("slow-1")
	if turn.Status != "completed" || turn.Attempts != 2 {
		t.Fatalf("turn after retry = %+v", turn)
	}
}

func TestFailureRetryRefusalAndEmptyFallback(t *testing.T) {
	env := newTestEnv(t, envOptions{})
	events, _ := env.chat(map[string]any{
		"client_turn_id": "fail-1",
		"question":       "FAILONCE Cascade question",
	})
	names := eventNames(events)
	if len(names) < 3 || names[0] != "start" || names[len(names)-1] != "error" {
		t.Fatalf("failure events = %v", names)
	}
	errEvent := events[len(events)-1].Data
	if errEvent["code"] != "generation_failed" || errEvent["retryable"] != true {
		t.Fatalf("error event = %v", errEvent)
	}
	turn, _, _ := env.chatSt.GetTurn("fail-1")
	if turn.Status != "failed" || turn.ErrorCode == nil || *turn.ErrorCode != "generation_failed" {
		t.Fatalf("failed turn = %+v", turn)
	}
	msgs, _ := env.chatSt.GetMessages(turn.ConversationID)
	if len(msgs) != 1 || msgs[0].Role != "user" {
		t.Fatalf("failed turn stored assistant rows: %+v", msgs)
	}
	// Retry same id/body succeeds (fake fails only on attempt 1).
	retryEvents, _ := env.chat(map[string]any{
		"client_turn_id":  "fail-1",
		"conversation_id": turn.ConversationID,
		"question":        "FAILONCE Cascade question",
	})
	if retryEvents[len(retryEvents)-1].Name != "done" {
		t.Fatalf("retry events = %v", eventNames(retryEvents))
	}
	turn, _, _ = env.chatSt.GetTurn("fail-1")
	if turn.Status != "completed" || turn.Attempts != 2 {
		t.Fatalf("retry turn = %+v", turn)
	}
	msgs, _ = env.chatSt.GetMessages(turn.ConversationID)
	if len(msgs) != 2 {
		t.Fatalf("retry messages = %d", len(msgs))
	}
	// Refusal: canonical phrase, refused flag true, stored sources kept for
	// the UI refusal hide rule.
	refuseEvents, _ := env.chat(map[string]any{"client_turn_id": "refuse-1", "question": "REFUSE Cascade question"})
	refuseDone := refuseEvents[len(refuseEvents)-1].Data
	refuseMsg := refuseDone["message"].(map[string]any)
	if refuseMsg["refused"] != true || !strings.HasPrefix(refuseMsg["content"].(string), "I don't have that information") {
		t.Fatalf("refusal message = %v", refuseMsg)
	}
	if strings.Contains(refuseMsg["content"].(string), "[1]") {
		t.Fatalf("refusal kept citation: %v", refuseMsg["content"])
	}
	// Empty visible output: thinking model spent budget -> never render
	// silence fallback, refused true.
	emptyEvents, _ := env.chat(map[string]any{"client_turn_id": "empty-1", "question": "EMPTY Cascade question"})
	emptyMsg := emptyEvents[len(emptyEvents)-1].Data["message"].(map[string]any)
	if emptyMsg["content"] != "I don't have that information." || emptyMsg["refused"] != true {
		t.Fatalf("empty fallback = %v", emptyMsg)
	}
	// Only deltas were none for the thinking-only response.
	for _, ev := range emptyEvents {
		if ev.Name == "delta" {
			t.Fatalf("unexpected delta in empty response: %v", ev)
		}
	}
}

func TestKnowledgeNotReadyAndMismatchErrors(t *testing.T) {
	env := newTestEnv(t, envOptions{skipIngest: true})
	events, _ := env.chat(map[string]any{"client_turn_id": "nok-1", "question": "Cascade question"})
	if names := eventNames(events); len(names) != 2 || names[0] != "start" || names[1] != "error" {
		t.Fatalf("not-ingested events = %v", names)
	}
	if events[1].Data["code"] != "knowledge_not_ingested" {
		t.Fatalf("not-ingested error = %v", events[1].Data)
	}
	turn, _, _ := env.chatSt.GetTurn("nok-1")
	if turn.Status != "failed" || turn.ErrorCode == nil || *turn.ErrorCode != "knowledge_not_ingested" {
		t.Fatalf("turn = %+v", turn)
	}
	// Metadata mismatch: populate the store with the configured metadata, then
	// reopen it expecting a different embedding model.
	oc := ollama.New(env.cfg.OllamaURL)
	meta := knowledge.Meta{EmbeddingModel: "test-embed", Dimensions: 4, GenerationID: "test-gen-1"}
	if _, err := knowledge.Ingest(context.Background(), env.know, oc, meta, env.cfg.DataDirs, env.cfg.Knowledge.BatchSize, nil); err != nil {
		t.Fatal(err)
	}
	env.know.Close()
	mismatchStore, err := knowledge.Open(env.knowDB, knowledge.Meta{
		EmbeddingModel: "other-embed", Dimensions: 4, GenerationID: "test-gen-1",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer mismatchStore.Close()
	engine := &rag.Engine{Cfg: env.cfg, Ollama: oc, Knowledge: mismatchStore}
	srv := api.New(env.cfg, env.chatSt, mismatchStore, oc, engine,
		fstest.MapFS{"index.html": {Data: []byte("ok")}}, log.New(io.Discard, "", 0))
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	raw, _ := json.Marshal(map[string]any{"client_turn_id": "mm-1", "question": "Cascade question"})
	resp, err := http.Post(ts.URL+"/api/chat", "application/json", bytes.NewReader(raw))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	reader := newSSEReader(resp.Body)
	var evs []sseEvent
	for {
		ev, err := reader.Next()
		if errors.Is(err, io.EOF) || err != nil {
			break
		}
		evs = append(evs, ev)
	}
	if len(evs) < 2 || evs[len(evs)-1].Name != "error" || evs[len(evs)-1].Data["code"] != "knowledge_metadata_mismatch" {
		t.Fatalf("mismatch events = %v", evs)
	}
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/bootstrap", nil)
	bResp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer bResp.Body.Close()
	var boot map[string]any
	_ = json.NewDecoder(bResp.Body).Decode(&boot)
	kh := boot["knowledge"].(map[string]any)
	if kh["ready"] != false || !strings.Contains(kh["reason"].(string), "metadata mismatch") {
		t.Fatalf("bootstrap knowledge = %v", kh)
	}
}

func TestIngestJobAPI(t *testing.T) {
	env := newTestEnv(t, envOptions{skipIngest: true})
	resp, obj := env.doJSON(http.MethodPost, "/api/ingest", nil, nil)
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("start ingest status %d: %v", resp.StatusCode, obj)
	}
	jobID := obj["job_id"].(string)
	if jobID == "" || obj["status"] != "running" {
		t.Fatalf("start job = %v", obj)
	}
	deadline := time.Now().Add(5 * time.Second)
	var job map[string]any
	for {
		r, j := env.doJSON(http.MethodGet, "/api/ingest/"+jobID, nil, nil)
		if r.StatusCode != http.StatusOK {
			t.Fatalf("job status %d", r.StatusCode)
		}
		job = j
		if job["status"] != "running" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("ingest job did not finish: %v", job)
		}
		time.Sleep(20 * time.Millisecond)
	}
	if job["status"] != "completed" {
		t.Fatalf("job failed: %v", job)
	}
	stats := job["stats"].(map[string]any)
	if stats["chunks"] != float64(3) || stats["documents"] != float64(3) {
		t.Fatalf("job stats = %v", stats)
	}
	_, boot := env.doJSON(http.MethodGet, "/api/bootstrap", nil, nil)
	if boot["knowledge"].(map[string]any)["ready"] != true {
		t.Fatalf("bootstrap after ingest = %v", boot["knowledge"])
	}
	// The store is now queryable.
	events, _ := env.chat(map[string]any{"client_turn_id": "after-ingest", "question": "Cascade question"})
	if events[len(events)-1].Name != "done" {
		t.Fatalf("chat after ingest = %v", eventNames(events))
	}
	r, o := env.doJSON(http.MethodGet, "/api/ingest/does-not-exist", nil, nil)
	if r.StatusCode != http.StatusNotFound || o["code"] != "ingest_job_not_found" {
		t.Fatalf("unknown job = %d %v", r.StatusCode, o)
	}
}

func TestChatsAPIStaticAndDelete(t *testing.T) {
	env := newTestEnv(t, envOptions{})
	resp, obj := env.doJSON(http.MethodGet, "/api/chats", nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("list %d", resp.StatusCode)
	}
	if convs := obj["conversations"].([]any); len(convs) != 0 {
		t.Fatalf("expected empty list: %v", convs)
	}
	// Create a chat, then delete it.
	events, _ := env.chat(map[string]any{"client_turn_id": "del-1", "question": "Can I substitute Cascade hops?"})
	convID := int64(events[0].Data["conversation_id"].(float64))
	// Missing chat endpoints.
	r, o := env.doJSON(http.MethodGet, "/api/chats/9999", nil, nil)
	if r.StatusCode != http.StatusNotFound || o["code"] != "conversation_not_found" {
		t.Fatalf("missing chat get: %d %v", r.StatusCode, o)
	}
	r, o = env.doJSON(http.MethodDelete, "/api/chats/9999", nil, nil)
	if r.StatusCode != http.StatusNotFound || o["code"] != "conversation_not_found" {
		t.Fatalf("missing chat delete: %d %v", r.StatusCode, o)
	}
	r, _ = env.doJSON(http.MethodDelete, fmt.Sprintf("/api/chats/%d", convID), nil, nil)
	if r.StatusCode != http.StatusNoContent {
		t.Fatalf("delete status %d", r.StatusCode)
	}
	_, obj = env.doJSON(http.MethodGet, "/api/chats", nil, nil)
	if len(obj["conversations"].([]any)) != 0 {
		t.Fatal("deleted conversation still listed")
	}
	// Static SPA serving + fallback + API 404.
	for path, want := range map[string]string{
		"/":            "<!doctype html>",
		"/chat/123":    "<!doctype html>",
		"/assets/a.js": "console.log",
	} {
		resp, err := http.Get(env.baseURL + path)
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), want) {
			t.Fatalf("GET %s = %d %q", path, resp.StatusCode, body)
		}
	}
	resp, err := http.Get(env.baseURL + "/assets/missing.js")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("missing asset status %d", resp.StatusCode)
	}
	r, o = env.doJSON(http.MethodGet, "/api/nope", nil, nil)
	if r.StatusCode != http.StatusNotFound || o["code"] != "not_found" {
		t.Fatalf("unknown API = %d %v", r.StatusCode, o)
	}
}
