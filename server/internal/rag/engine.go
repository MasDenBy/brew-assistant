package rag

import (
	"context"
	"fmt"
	"strings"

	"brew-assistant/server/internal/config"
	"brew-assistant/server/internal/knowledge"
	"brew-assistant/server/internal/ollama"
)

// Engine wires retrieval and generation to Ollama + the SQLite knowledge
// store using the shared config.
type Engine struct {
	Cfg       *config.Config
	Ollama    *ollama.Client
	Knowledge *knowledge.Store
}

// EmbedQuery embeds a retrieval query with the document model's query prefix.
func (e *Engine) EmbedQuery(ctx context.Context, query string) ([]float32, error) {
	model := e.Cfg.Knowledge.EmbeddingModel
	input := knowledge.QueryInputWithTemplate(e.Cfg.Knowledge.QueryTemplate, query)
	vecs, err := e.Ollama.Embed(ctx, model, []string{input})
	if err != nil {
		return nil, fmt.Errorf("embed query with %s: %w", model, err)
	}
	if len(vecs) != 1 {
		return nil, fmt.Errorf("embed query returned %d vectors", len(vecs))
	}
	return vecs[0], nil
}

// RetrieveScored embeds the query and runs exact cosine search, returning
// chunks with their cosine scores. k <= 0 uses config top_k.
func (e *Engine) RetrieveScored(ctx context.Context, query string, k int, types []string) ([]knowledge.ScoredChunk, error) {
	if k <= 0 {
		k = e.Cfg.TopK
	}
	vec, err := e.EmbedQuery(ctx, query)
	if err != nil {
		return nil, err
	}
	return e.Knowledge.Search(vec, k, types)
}

// Retrieve embeds the query and runs exact cosine search with optional type
// filtering. k <= 0 uses config top_k.
func (e *Engine) Retrieve(ctx context.Context, query string, k int, types []string) ([]knowledge.Chunk, error) {
	hits, err := e.RetrieveScored(ctx, query, k, types)
	if err != nil {
		return nil, err
	}
	docs := make([]knowledge.Chunk, len(hits))
	for i, h := range hits {
		docs[i] = h.Chunk
	}
	return docs, nil
}

// StreamGeneration streams an answer from Ollama, honoring reasoning/thinking
// disabling from the model settings. Returns raw visible text.
func (e *Engine) StreamGeneration(
	ctx context.Context,
	model string,
	temperature float64,
	messages []ollama.Message,
	onDelta func(string) error,
) (string, error) {
	settings := e.Cfg.Settings(model)
	req := ollama.ChatRequest{
		Model:    model,
		Messages: messages,
		Options: ollama.ChatOptions{
			Temperature: temperature,
			NumCtx:      settings.NumCtx,
		},
		Think: settings.Reasoning,
	}
	return e.Ollama.ChatStream(ctx, req, onDelta)
}

// HistoryFromMessages converts persisted chat messages to model history
// turns (roles normalized, current user turn excluded by the caller).
func HistoryFromMessages(messages []TurnMessage) []HistoryTurn {
	out := make([]HistoryTurn, 0, len(messages))
	for _, m := range messages {
		if m.Role != "user" && m.Role != "assistant" {
			continue
		}
		out = append(out, HistoryTurn{Role: m.Role, Content: m.Content})
	}
	return out
}

// TurnMessage is the minimal persisted-message projection needed for history.
type TurnMessage struct {
	Role    string
	Content string
}

// NormalizeScope returns a stable, sorted, non-empty scope slice for request
// hashing and storage; nil/empty means search everything.
func NormalizeScope(scope []string) []string {
	if len(scope) == 0 {
		return nil
	}
	seen := map[string]bool{}
	out := make([]string, 0, len(scope))
	for _, s := range scope {
		s = strings.TrimSpace(s)
		if s == "" || seen[s] {
			continue
		}
		seen[s] = true
		out = append(out, s)
	}
	if len(out) == 0 {
		return nil
	}
	for i := 1; i < len(out); i++ {
		for j := i; j > 0 && out[j] < out[j-1]; j-- {
			out[j], out[j-1] = out[j-1], out[j]
		}
	}
	return out
}
