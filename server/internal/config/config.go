// Package config loads config.yaml for the Go server.
//
// config.yaml stays the single source of truth for chat models, generation
// settings, data directories and database paths. Relative paths resolve
// against the directory containing config.yaml (the project root), mirroring
// Python's config.py.
package config

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"gopkg.in/yaml.v3"
)

// ModelOverride carries per-model overrides from config.yaml's `models:` map.
type ModelOverride struct {
	Temperature *float64 `yaml:"temperature"`
	NumCtx      *int     `yaml:"num_ctx"`
	Reasoning   *bool    `yaml:"reasoning"`
}

// ModelSettings is the effective configuration for one chat model.
type ModelSettings struct {
	Temperature float64
	NumCtx      int
	Reasoning   bool
}

// ModelCandidate is one entry for the UI model selector.
type ModelCandidate struct {
	Name string `json:"name"`
}

// KnowledgeConfig holds Go-side knowledge-store settings. They live under
// `knowledge:` in config.yaml so the frozen Python app can keep using its
// sentence-transformers `embedding_model` key while both apps coexist.
type KnowledgeConfig struct {
	EmbeddingModel      string `yaml:"embedding_model"`
	EmbeddingDimensions int    `yaml:"embedding_dimensions"`
	GenerationID        string `yaml:"generation_id"`
	BatchSize           int    `yaml:"batch_size"`
	QueryTemplate       string `yaml:"query_template"`
	DocumentTemplate    string `yaml:"document_template"`
}

// ServerConfig holds HTTP listener settings.
type ServerConfig struct {
	Addr string `yaml:"addr"`
}

// Config is the resolved application configuration.
type Config struct {
	Root string

	Model              string
	Models             map[string]ModelOverride
	ModelOrder         []string
	Temperature        float64
	TopK               int
	NumCtx             int
	Reasoning          bool
	MaxHistoryTurns    int
	ResponseTokenRatio float64

	DataDir     string
	DataDirs    []string
	ChromaDir   string
	Knowledge   KnowledgeConfig
	KnowledgeDB string
	ChatDB      string
	UserDB      string
	OllamaURL   string
	Server      ServerConfig
}

type rawConfig struct {
	Model              string          `yaml:"model"`
	Models             yaml.Node       `yaml:"models"`
	Temperature        *float64        `yaml:"temperature"`
	TopK               *int            `yaml:"top_k"`
	NumCtx             *int            `yaml:"num_ctx"`
	Reasoning          *bool           `yaml:"reasoning"`
	MaxHistoryTurns    *int            `yaml:"max_history_turns"`
	ResponseTokenRatio *float64        `yaml:"response_token_ratio"`
	DataDir            string          `yaml:"data_dir"`
	DataDirs           []string        `yaml:"data_dirs"`
	ChromaDir          string          `yaml:"chroma_dir"`
	EmbeddingModel     string          `yaml:"embedding_model"`
	KnowledgeDB        string          `yaml:"knowledge_db"`
	Knowledge          KnowledgeConfig `yaml:"knowledge"`
	ChatDB             string          `yaml:"chat_db"`
	UserDB             string          `yaml:"user_db"`
	OllamaURL          string          `yaml:"ollama_url"`
	Server             ServerConfig    `yaml:"server"`
}

// Load reads the YAML file at path and resolves paths against its directory.
func Load(path string) (*Config, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, fmt.Errorf("resolve config path: %w", err)
	}
	data, err := os.ReadFile(abs)
	if err != nil {
		return nil, fmt.Errorf("read config: %w", err)
	}
	var raw rawConfig
	if err := yaml.Unmarshal(data, &raw); err != nil {
		return nil, fmt.Errorf("parse config: %w", err)
	}
	root := filepath.Dir(abs)

	cfg := &Config{
		Root:               root,
		Model:              strings.TrimSpace(raw.Model),
		Models:             map[string]ModelOverride{},
		Temperature:        defaultFloat(raw.Temperature, 0.3),
		TopK:               defaultInt(raw.TopK, 8),
		NumCtx:             defaultInt(raw.NumCtx, 16384),
		Reasoning:          defaultBool(raw.Reasoning, false),
		MaxHistoryTurns:    defaultInt(raw.MaxHistoryTurns, 0),
		ResponseTokenRatio: defaultFloat(raw.ResponseTokenRatio, 0.10),
		ChromaDir:          resolve(root, raw.ChromaDir, "data/chroma_db"),
		KnowledgeDB:        resolve(root, raw.KnowledgeDB, "data/knowledge.db"),
		ChatDB:             resolve(root, raw.ChatDB, "data/chats.db"),
		UserDB:             resolve(root, raw.UserDB, "data/user_data/brew.db"),
		OllamaURL:          strings.TrimRight(strings.TrimSpace(raw.OllamaURL), "/"),
		Server:             raw.Server,
	}
	if raw.DataDir != "" {
		cfg.DataDir = resolve(root, raw.DataDir, "")
	}
	for _, entry := range raw.DataDirs {
		if strings.TrimSpace(entry) == "" {
			continue
		}
		if filepath.IsAbs(entry) {
			cfg.DataDirs = append(cfg.DataDirs, filepath.Clean(entry))
		} else {
			cfg.DataDirs = append(cfg.DataDirs, filepath.Clean(filepath.Join(root, entry)))
		}
	}
	if cfg.Model == "" {
		return nil, fmt.Errorf("config: `model` is required")
	}
	if cfg.TopK < 1 {
		cfg.TopK = 8
	}
	if cfg.NumCtx < 512 {
		cfg.NumCtx = 16384
	}
	if cfg.OllamaURL == "" {
		cfg.OllamaURL = "http://localhost:11434"
	}
	if strings.TrimSpace(cfg.Server.Addr) == "" {
		cfg.Server.Addr = "127.0.0.1:8080"
	}

	cfg.Knowledge = raw.Knowledge
	cfg.Knowledge.EmbeddingModel = strings.TrimSpace(cfg.Knowledge.EmbeddingModel)
	if cfg.Knowledge.EmbeddingModel == "" {
		// Fall back to the top-level key (older config files).
		cfg.Knowledge.EmbeddingModel = strings.TrimSpace(raw.EmbeddingModel)
	}
	if cfg.Knowledge.EmbeddingModel == "" {
		cfg.Knowledge.EmbeddingModel = "qwen3-embedding:0.6b"
	}
	if cfg.Knowledge.EmbeddingDimensions == 0 {
		cfg.Knowledge.EmbeddingDimensions = 1024
	}
	if strings.TrimSpace(cfg.Knowledge.GenerationID) == "" {
		cfg.Knowledge.GenerationID = "1"
	}
	if cfg.Knowledge.BatchSize <= 0 {
		cfg.Knowledge.BatchSize = 16
	}
	if strings.TrimSpace(cfg.Knowledge.QueryTemplate) == "" {
		cfg.Knowledge.QueryTemplate = "Instruct: Given a brewing question, retrieve relevant brewing documents that answer the question\nQuery: {text}"
	}
	if strings.TrimSpace(cfg.Knowledge.DocumentTemplate) == "" {
		cfg.Knowledge.DocumentTemplate = "{text}"
	}

	// `models:` is a map whose row order is the UI shortlist order. Decode
	// through the YAML node so the order is preserved.
	cfg.Models, cfg.ModelOrder = parseModels(&raw.Models)
	return cfg, nil
}

func parseModels(node *yaml.Node) (map[string]ModelOverride, []string) {
	out := map[string]ModelOverride{}
	var order []string
	if node == nil || node.Kind != yaml.MappingNode {
		return out, order
	}
	for i := 0; i+1 < len(node.Content); i += 2 {
		key := node.Content[i].Value
		val := node.Content[i+1]
		var ov ModelOverride
		if val.Kind == yaml.MappingNode {
			if err := val.Decode(&ov); err != nil {
				ov = ModelOverride{}
			}
		}
		out[key] = ov
		order = append(order, key)
	}
	return out, order
}

// Settings returns effective settings for one model: per-model override over
// global defaults.
func (c *Config) Settings(model string) ModelSettings {
	ov := c.Models[model]
	s := ModelSettings{
		Temperature: c.Temperature,
		NumCtx:      c.NumCtx,
		Reasoning:   c.Reasoning,
	}
	if ov.Temperature != nil {
		s.Temperature = *ov.Temperature
	}
	if ov.NumCtx != nil {
		s.NumCtx = *ov.NumCtx
	}
	if ov.Reasoning != nil {
		s.Reasoning = *ov.Reasoning
	}
	return s
}

// ModelCandidates returns the model selector order, mirroring app.py:
// configured candidates (pulled first, then unpulled, both in config order),
// then any other installed models; the default is always present.
func (c *Config) ModelCandidates(installed []string) []string {
	present := map[string]bool{}
	for _, name := range installed {
		present[name] = true
	}
	var names []string
	add := func(name string) {
		if name == "" {
			return
		}
		for _, n := range names {
			if n == name {
				return
			}
		}
		names = append(names, name)
	}
	if len(c.ModelOrder) > 0 {
		for _, name := range c.ModelOrder {
			if present[name] {
				add(name)
			}
		}
		for _, name := range c.ModelOrder {
			if !present[name] {
				add(name)
			}
		}
		others := append([]string(nil), installed...)
		// stable deterministic order
		for i := 1; i < len(others); i++ {
			for j := i; j > 0 && others[j] < others[j-1]; j-- {
				others[j], others[j-1] = others[j-1], others[j]
			}
		}
		for _, name := range others {
			if _, ok := c.Models[name]; !ok {
				add(name)
			}
		}
		if c.Model != "" {
			// Python inserts default at front only when not present; if present
			// it stays in its shortlist position.
			found := false
			for _, n := range names {
				if n == c.Model {
					found = true
					break
				}
			}
			if !found {
				names = append([]string{c.Model}, names...)
			}
		}
		return names
	}
	// No configured shortlist: every installed model, default inserted first.
	others := append([]string(nil), installed...)
	for i := 1; i < len(others); i++ {
		for j := i; j > 0 && others[j] < others[j-1]; j-- {
			others[j], others[j-1] = others[j-1], others[j]
		}
	}
	add(c.Model)
	for _, name := range others {
		add(name)
	}
	return names
}

// HistoryBudget returns (num_ctx, reserved_response_tokens, max_history_turns)
// matching rag._history_settings.
func (c *Config) HistoryBudget(model string) (int, int, int) {
	s := c.Settings(model)
	reserved := int(float64(s.NumCtx) * c.ResponseTokenRatio)
	if reserved < 512 {
		reserved = 512
	}
	return s.NumCtx, reserved, c.MaxHistoryTurns
}

func resolve(root, value, fallback string) string {
	if strings.TrimSpace(value) == "" {
		value = fallback
	}
	if value == "" {
		return ""
	}
	if filepath.IsAbs(value) {
		return filepath.Clean(value)
	}
	return filepath.Clean(filepath.Join(root, value))
}

func defaultFloat(p *float64, def float64) float64 {
	if p == nil {
		return def
	}
	return *p
}

func defaultInt(p *int, def int) int {
	if p == nil {
		return def
	}
	return *p
}

func defaultBool(p *bool, def bool) bool {
	if p == nil {
		return def
	}
	return *p
}
