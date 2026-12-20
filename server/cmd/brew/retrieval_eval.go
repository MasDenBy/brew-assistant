package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"brew-assistant/server/internal/config"
	"brew-assistant/server/internal/knowledge"
	"brew-assistant/server/internal/ollama"
	"brew-assistant/server/internal/rag"
)

type evalGoldenFile struct {
	Rows []evalGoldenRow `json:"rows"`
}

type evalGoldenRow struct {
	Row             int      `json:"row"`
	Question        string   `json:"question"`
	RetrievalScored bool     `json:"retrieval_scored"`
	RequiredSources []string `json:"required_sources"`
}

type retrievalReport struct {
	Backend        string         `json:"backend"`
	EmbeddingModel string         `json:"embedding_model"`
	Dimensions     int            `json:"dimensions"`
	GenerationID   string         `json:"generation_id"`
	TopK           int            `json:"top_k"`
	GeneratedAt    string         `json:"generated_at"`
	Rows           []retrievalRow `json:"rows"`
}

type retrievalRow struct {
	Row      int            `json:"row"`
	Question string         `json:"question"`
	Results  []retrievalHit `json:"results"`
}

type retrievalHit struct {
	Rank   int     `json:"rank"`
	Source string  `json:"source"`
	Title  string  `json:"title"`
	Type   string  `json:"type"`
	Score  float64 `json:"score"`
}

// runRetrievalEval evaluates the golden retrieval set against the Go
// knowledge store without invoking an LLM. All types are searched; the query
// is embedded with EmbeddingGemma's query prefix and scored by exact cosine
// similarity (the same path used by /api/chat).
func runRetrievalEval(args []string) error {
	fs := flag.NewFlagSet("retrieval-eval", flag.ContinueOnError)
	configPath := fs.String("config", "config.yaml", "path to config.yaml")
	goldenPath := fs.String("golden", filepath.Join("tests", "retrieval_golden.json"), "path to retrieval golden JSON")
	outPath := fs.String("out", "", "write report JSON here (default stdout)")
	topK := fs.Int("top-k", 0, "number of results per question (default config top_k)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	cfg, err := config.Load(*configPath)
	if err != nil {
		return err
	}
	raw, err := os.ReadFile(*goldenPath)
	if err != nil {
		return fmt.Errorf("read golden file: %w", err)
	}
	var golden evalGoldenFile
	if err := json.Unmarshal(raw, &golden); err != nil {
		return fmt.Errorf("parse golden file: %w", err)
	}
	if len(golden.Rows) == 0 {
		return fmt.Errorf("golden file has no rows")
	}
	if *topK == 0 {
		*topK = cfg.TopK
	}
	meta := metaFromConfig(cfg)
	know, err := knowledge.Open(cfg.KnowledgeDB, meta)
	if err != nil {
		return fmt.Errorf("open knowledge store: %w", err)
	}
	defer know.Close()
	oc := ollama.New(cfg.OllamaURL)
	engine := &rag.Engine{Cfg: cfg, Ollama: oc, Knowledge: know}

	report := retrievalReport{
		Backend:        "go-embedding",
		EmbeddingModel: meta.EmbeddingModel,
		Dimensions:     meta.Dimensions,
		GenerationID:   meta.GenerationID,
		TopK:           *topK,
		GeneratedAt:    time.Now().UTC().Format(time.RFC3339),
		Rows:           make([]retrievalRow, 0, len(golden.Rows)),
	}
	for _, grow := range golden.Rows {
		ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
		hits, err := engine.RetrieveScored(ctx, grow.Question, *topK, nil)
		cancel()
		if err != nil {
			return fmt.Errorf("row %d (%s): %w", grow.Row, grow.Question, err)
		}
		row := retrievalRow{Row: grow.Row, Question: grow.Question, Results: make([]retrievalHit, 0, len(hits))}
		for i, hit := range hits {
			row.Results = append(row.Results, retrievalHit{
				Rank:   i + 1,
				Source: hit.Chunk.Source,
				Title:  hit.Chunk.Title,
				Type:   hit.Chunk.Type,
				Score:  hit.Score,
			})
		}
		report.Rows = append(report.Rows, row)
	}
	data, err := json.MarshalIndent(report, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	if *outPath != "" {
		if err := os.MkdirAll(filepath.Dir(*outPath), 0o755); err != nil {
			return err
		}
		if err := os.WriteFile(*outPath, data, 0o644); err != nil {
			return err
		}
		fmt.Fprintf(os.Stderr, "wrote %d-row retrieval report to %s\n", len(report.Rows), *outPath)
		return nil
	}
	_, err = os.Stdout.Write(data)
	return err
}
