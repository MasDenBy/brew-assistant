package config

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func writeConfig(t *testing.T, dir, body string) string {
	t.Helper()
	path := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoadProjectConfig(t *testing.T) {
	path := filepath.Join("..", "..", "..", "config.yaml")
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Model != "qwen2.5:7b" || cfg.TopK != 8 || cfg.NumCtx != 16384 || cfg.Temperature != 0.3 {
		t.Fatalf("unexpected global settings: %+v", cfg)
	}
	if cfg.Knowledge.EmbeddingModel != "qwen3-embedding:0.6b" || cfg.Knowledge.EmbeddingDimensions != 1024 || cfg.Knowledge.GenerationID != "2" {
		t.Fatalf("unexpected knowledge config: %+v", cfg.Knowledge)
	}
	if cfg.Knowledge.QueryTemplate != "Instruct: Given a brewing question, retrieve relevant brewing documents that answer the question\nQuery: {text}" || cfg.Knowledge.DocumentTemplate != "{text}" {
		t.Fatalf("unexpected knowledge templates: %+v", cfg.Knowledge)
	}
	if filepath.Base(cfg.KnowledgeDB) != "knowledge.db" || !filepath.IsAbs(cfg.KnowledgeDB) {
		t.Fatalf("knowledge db path: %s", cfg.KnowledgeDB)
	}
	if filepath.Base(cfg.ChatDB) != "chats.db" || !filepath.IsAbs(cfg.ChatDB) {
		t.Fatalf("chat db path: %s", cfg.ChatDB)
	}
	if len(cfg.DataDirs) != 1 || filepath.Base(cfg.DataDirs[0]) != "collected_data" {
		t.Fatalf("data dirs: %v", cfg.DataDirs)
	}
	if cfg.Server.Addr != "127.0.0.1:8080" {
		t.Fatalf("server addr: %q", cfg.Server.Addr)
	}
	// Global embedding_model stays the Python sentence-transformers value so
	// the frozen reference app keeps working.
	if cfg.Knowledge.EmbeddingModel == "all-MiniLM-L6-v2" {
		t.Fatal("Go knowledge embedding model fell back to the Python model")
	}
	if got := cfg.ModelOrder; !reflect.DeepEqual(got, []string{"qwen2.5:7b", "gemma4:12b", "qwen3.5:9b", "mistral:7b"}) {
		t.Fatalf("model order = %v", got)
	}
	// Per-model override wins; unset keys fall through to globals.
	mistral := cfg.Settings("mistral:7b")
	if mistral.Temperature != 0.3 || mistral.NumCtx != 16384 || mistral.Reasoning != false {
		t.Fatalf("mistral settings: %+v", mistral)
	}
}

func TestDefaultsAndPathResolution(t *testing.T) {
	dir := t.TempDir()
	path := writeConfig(t, dir, "model: m1\nmodels:\n  m2: {temperature: 0.1, num_ctx: 4096, reasoning: true}\n  m1: {}\n")
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Root != dir {
		t.Fatalf("root = %q want %q", cfg.Root, dir)
	}
	if cfg.TopK != 8 || cfg.NumCtx != 16384 || cfg.Temperature != 0.3 || cfg.ResponseTokenRatio != 0.10 {
		t.Fatalf("defaults wrong: %+v", cfg)
	}
	if cfg.Knowledge.EmbeddingModel != "qwen3-embedding:0.6b" || cfg.Knowledge.EmbeddingDimensions != 1024 || cfg.Knowledge.GenerationID != "1" || cfg.Knowledge.BatchSize != 16 {
		t.Fatalf("knowledge defaults wrong: %+v", cfg.Knowledge)
	}
	if !strings.Contains(cfg.Knowledge.QueryTemplate, "Instruct:") || cfg.Knowledge.DocumentTemplate != "{text}" {
		t.Fatalf("knowledge template defaults wrong: %+v", cfg.Knowledge)
	}
	if cfg.KnowledgeDB != filepath.Join(dir, "data", "knowledge.db") {
		t.Fatalf("knowledge db not resolved against config dir: %s", cfg.KnowledgeDB)
	}
	if cfg.ChatDB != filepath.Join(dir, "data", "chats.db") {
		t.Fatalf("chat db not resolved: %s", cfg.ChatDB)
	}
	if cfg.OllamaURL != "http://localhost:11434" || cfg.Server.Addr != "127.0.0.1:8080" {
		t.Fatalf("urls: %s %s", cfg.OllamaURL, cfg.Server.Addr)
	}
	ov := cfg.Settings("m2")
	if ov.Temperature != 0.1 || ov.NumCtx != 4096 || !ov.Reasoning {
		t.Fatalf("per-model override not applied: %+v", ov)
	}
	base := cfg.Settings("m1")
	if base.Temperature != 0.3 || base.NumCtx != 16384 || base.Reasoning {
		t.Fatalf("global defaults wrong: %+v", base)
	}
	unknown := cfg.Settings("unknown")
	if unknown != base {
		t.Fatalf("unknown model should get globals: %+v", unknown)
	}
	num, reserved, maxTurns := cfg.HistoryBudget("m2")
	if num != 4096 || reserved != 512 || maxTurns != 0 {
		t.Fatalf("history budget = %d %d %d", num, reserved, maxTurns)
	}
}

func TestModelCandidatesOrder(t *testing.T) {
	dir := t.TempDir()
	path := writeConfig(t, dir, "model: default:1\nmodels:\n  a: {}\n  b: {}\n  c: {}\n")
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	// installed: c, x, b -> pulled candidates in config order (b, c), then
	// unpulled (a), then other installed sorted (x), default inserted first.
	got := cfg.ModelCandidates([]string{"c", "x", "b"})
	want := []string{"default:1", "b", "c", "a", "x"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("candidates = %v, want %v", got, want)
	}
	// Without a shortlist: installed sorted with default first.
	dir2 := t.TempDir()
	cfg2, err := Load(writeConfig(t, dir2, "model: z:1\n"))
	if err != nil {
		t.Fatal(err)
	}
	got = cfg2.ModelCandidates([]string{"c", "a", "z:1"})
	want = []string{"z:1", "a", "c"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("no-shortlist candidates = %v, want %v", got, want)
	}
}

func TestMissingModelIsError(t *testing.T) {
	dir := t.TempDir()
	if _, err := Load(writeConfig(t, dir, "top_k: 4\n")); err == nil {
		t.Fatal("expected missing model error")
	}
}
