package knowledge

import (
	"context"
	"fmt"
	"strings"
	"unicode/utf8"
)

// Embedder is the Ollama /api/embed subset used by ingestion and retrieval.
type Embedder interface {
	Embed(ctx context.Context, model string, inputs []string) ([][]float32, error)
}

// Default embedding input templates (Qwen3-Embedding query instruction;
// documents are embedded as-is).
const (
	DefaultQueryTemplate    = "Instruct: Given a brewing question, retrieve relevant brewing documents that answer the question\nQuery: {text}"
	DefaultDocumentTemplate = "{text}"
)

// EmbedTemplates are the configured query/document prefixes applied before
// calling /api/embed. Switching embedding families usually requires different
// templates, a new dimension, and a new generation_id.
type EmbedTemplates struct {
	QueryTemplate    string
	DocumentTemplate string
}

// QueryInputWithTemplate applies {text} to the query template.
func QueryInputWithTemplate(template, question string) string {
	if strings.TrimSpace(template) == "" {
		template = DefaultQueryTemplate
	}
	return strings.ReplaceAll(template, "{text}", question)
}

// DocumentInputWithTemplate applies {title}/{text} to the document template.
// Untitled chunks use `none` for {title}.
func DocumentInputWithTemplate(template, title, content string) string {
	if strings.TrimSpace(template) == "" {
		template = DefaultDocumentTemplate
	}
	if strings.TrimSpace(title) == "" {
		title = "none"
	}
	out := strings.ReplaceAll(template, "{title}", title)
	return strings.ReplaceAll(out, "{text}", content)
}

// QueryInput applies the default query template.
func QueryInput(question string) string {
	return QueryInputWithTemplate("", question)
}

// DocumentInput applies the default document template.
func DocumentInput(title, content string) string {
	return DocumentInputWithTemplate("", title, content)
}

// IngestStats summarizes one ingest run.
type IngestStats struct {
	Documents      int            `json:"documents"`
	Chunks         int            `json:"chunks"`
	SplitDocs      int            `json:"split_docs"`
	ChunksByType   map[string]int `json:"chunks_by_type"`
	Capped         int            `json:"capped"`
	Longest        int            `json:"longest"`
	Warnings       []string       `json:"warnings,omitempty"`
	Build          BuildInfo      `json:"build"`
	DataDirs       []string       `json:"data_dirs"`
	EmbeddingModel string         `json:"embedding_model"`
}

// Ingest loads, chunks, embeds and atomically replaces the active build.
func Ingest(
	ctx context.Context,
	store *Store,
	embedder Embedder,
	meta Meta,
	dataDirs []string,
	batchSize int,
	progress func(stage string, done, total int),
) (IngestStats, error) {
	if batchSize <= 0 {
		batchSize = 16
	}
	stats := IngestStats{ChunksByType: map[string]int{}, DataDirs: dataDirs, EmbeddingModel: meta.EmbeddingModel}
	docs, warnings := LoadDocuments(dataDirs)
	stats.Warnings = warnings
	stats.Documents = len(docs)
	if len(docs) == 0 {
		return stats, fmt.Errorf("no .md/.txt/.xml/.csv documents found under: %s", strings.Join(dataDirs, ", "))
	}
	if progress != nil {
		progress("chunking", 0, len(docs))
	}
	chunks, nSplit := ChunkDocuments(docs)
	stats.SplitDocs = nSplit
	stats.Chunks = len(chunks)
	for _, ch := range chunks {
		stats.ChunksByType[ch.Type]++
		if _, ok := ch.Extra["truncated"].(bool); ok {
			stats.Capped++
		}
		if n := utf8.RuneCountInString(ch.Content); n > stats.Longest {
			stats.Longest = n
		}
	}
	if len(chunks) == 0 {
		return stats, fmt.Errorf("no chunks produced from %d documents", len(docs))
	}

	vectors := make([][]float32, 0, len(chunks))
	for start := 0; start < len(chunks); start += batchSize {
		if err := ctx.Err(); err != nil {
			return stats, err
		}
		end := start + batchSize
		if end > len(chunks) {
			end = len(chunks)
		}
		inputs := make([]string, 0, end-start)
		for _, ch := range chunks[start:end] {
			inputs = append(inputs, DocumentInputWithTemplate(meta.Templates.DocumentTemplate, ch.Title, ch.Content))
		}
		batch, err := embedder.Embed(ctx, meta.EmbeddingModel, inputs)
		if err != nil {
			return stats, fmt.Errorf("embed chunks %d..%d: %w", start, end-1, err)
		}
		if len(batch) != len(inputs) {
			return stats, fmt.Errorf("embedder returned %d vectors for %d inputs", len(batch), len(inputs))
		}
		for i, vec := range batch {
			if len(vec) != meta.Dimensions {
				return stats, fmt.Errorf(
					"embedding model %q returned %d dimensions for chunk %d, configured knowledge.embedding_dimensions is %d",
					meta.EmbeddingModel, len(vec), start+i, meta.Dimensions,
				)
			}
			vectors = append(vectors, vec)
		}
		if progress != nil {
			progress("embedding", end, len(chunks))
		}
	}
	if len(vectors) != len(chunks) {
		return stats, fmt.Errorf("embedded %d vectors for %d chunks", len(vectors), len(chunks))
	}
	if progress != nil {
		progress("storing", len(chunks), len(chunks))
	}
	build, err := store.ReplaceBuild(ctx, meta, chunks, vectors)
	if err != nil {
		return stats, err
	}
	stats.Build = build
	return stats, nil
}
