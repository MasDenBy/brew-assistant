// Command brew is the Go rewrite server and ingestion CLI.
//
// Usage:
//
//	brew [serve] [-config config.yaml] [-addr 127.0.0.1:8080]
//	brew ingest  [-config config.yaml]
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"brew-assistant/server/internal/api"
	"brew-assistant/server/internal/chats"
	"brew-assistant/server/internal/config"
	"brew-assistant/server/internal/knowledge"
	"brew-assistant/server/internal/ollama"
	"brew-assistant/server/internal/rag"
	"brew-assistant/server/internal/webui"
)

func main() {
	args := os.Args[1:]
	cmd := "serve"
	if len(args) > 0 && (args[0] == "serve" || args[0] == "ingest" || args[0] == "retrieval-eval" || args[0] == "help" || args[0] == "-h" || args[0] == "--help") {
		cmd = args[0]
		args = args[1:]
	}
	var err error
	switch cmd {
	case "serve":
		err = runServe(args)
	case "ingest":
		err = runIngest(args)
	case "retrieval-eval":
		err = runRetrievalEval(args)
	case "help", "-h", "--help":
		usage()
		return
	default:
		err = fmt.Errorf("unknown command %q", cmd)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "brew:", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage:")
	fmt.Fprintln(os.Stderr, "  brew [serve] [-config config.yaml] [-addr 127.0.0.1:8080]")
	fmt.Fprintln(os.Stderr, "  brew ingest  [-config config.yaml]")
	fmt.Fprintln(os.Stderr, "  brew retrieval-eval [-config config.yaml] [-golden tests/retrieval_golden.json] [-out report.json] [-top-k 8]")
}

func metaFromConfig(cfg *config.Config) knowledge.Meta {
	return knowledge.Meta{
		EmbeddingModel: cfg.Knowledge.EmbeddingModel,
		Dimensions:     cfg.Knowledge.EmbeddingDimensions,
		GenerationID:   cfg.Knowledge.GenerationID,
		Templates: knowledge.EmbedTemplates{
			QueryTemplate:    cfg.Knowledge.QueryTemplate,
			DocumentTemplate: cfg.Knowledge.DocumentTemplate,
		},
	}
}

func runServe(args []string) error {
	fs := flag.NewFlagSet("serve", flag.ContinueOnError)
	configPath := fs.String("config", "config.yaml", "path to config.yaml")
	addr := fs.String("addr", "", "listen address (default from config.yaml server.addr, else 127.0.0.1:8080)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	cfg, err := config.Load(*configPath)
	if err != nil {
		return err
	}
	if *addr != "" {
		cfg.Server.Addr = *addr
	}
	logger := log.New(os.Stdout, "brew: ", log.LstdFlags)

	chatStore, err := chats.Open(cfg.ChatDB)
	if err != nil {
		return fmt.Errorf("open chat store: %w", err)
	}
	defer chatStore.Close()

	know, err := knowledge.Open(cfg.KnowledgeDB, metaFromConfig(cfg))
	if err != nil {
		return fmt.Errorf("open knowledge store: %w", err)
	}
	defer know.Close()

	oc := ollama.New(cfg.OllamaURL)
	engine := &rag.Engine{Cfg: cfg, Ollama: oc, Knowledge: know}
	srv := api.New(cfg, chatStore, know, oc, engine, webui.FS(), logger)

	httpServer := &http.Server{
		Addr:              cfg.Server.Addr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	errCh := make(chan error, 1)
	go func() {
		logger.Printf("listening on http://%s (config %s, embedding %s, chat db %s)",
			cfg.Server.Addr, cfg.Root, cfg.Knowledge.EmbeddingModel, cfg.ChatDB)
		errCh <- httpServer.ListenAndServe()
	}()
	select {
	case <-ctx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = httpServer.Shutdown(shutdownCtx)
		return nil
	case err := <-errCh:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	}
}

func runIngest(args []string) error {
	fs := flag.NewFlagSet("ingest", flag.ContinueOnError)
	configPath := fs.String("config", "config.yaml", "path to config.yaml")
	if err := fs.Parse(args); err != nil {
		return err
	}
	cfg, err := config.Load(*configPath)
	if err != nil {
		return err
	}
	know, err := knowledge.Open(cfg.KnowledgeDB, metaFromConfig(cfg))
	if err != nil {
		return fmt.Errorf("open knowledge store: %w", err)
	}
	defer know.Close()
	oc := ollama.New(cfg.OllamaURL)
	meta := metaFromConfig(cfg)
	fmt.Printf("Loaded data dirs: %v\n", cfg.DataDirs)
	fmt.Printf("Embedding model: %s (dimensions %d, generation %s)\n",
		meta.EmbeddingModel, meta.Dimensions, meta.GenerationID)
	stats, err := knowledge.Ingest(
		context.Background(), know, oc, meta, cfg.DataDirs, cfg.Knowledge.BatchSize,
		func(stage string, done, total int) {
			if stage == "embedding" {
				fmt.Printf("  %s %d/%d\n", stage, done, total)
			}
		},
	)
	for _, w := range stats.Warnings {
		fmt.Println(w)
	}
	if err != nil {
		return err
	}
	fmt.Printf("Loaded %d documents from %d data dir(s)\n", stats.Documents, len(cfg.DataDirs))
	fmt.Printf("Chunked into %d chunks (%d docs were split; recipe/table/bjcp_style never split)\n",
		stats.Chunks, stats.SplitDocs)
	fmt.Printf("Stored %d chunks in knowledge build %d at %s\n", stats.Chunks, stats.Build.BuildID, know.Path())
	fmt.Printf("By type: %v | capped=%d at %d chars | longest=%d\n",
		stats.ChunksByType, stats.Capped, knowledge.MaxEntityChars, stats.Longest)
	return nil
}
