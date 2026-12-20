// Package api exposes the local HTTP API (REST + SSE) and serves the
// embedded React SPA on the same origin.
package api

import (
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"log"
	"net/http"
	"net/url"
	"path"
	"strconv"
	"strings"

	"brew-assistant/server/internal/chats"
	"brew-assistant/server/internal/config"
	"brew-assistant/server/internal/knowledge"
	"brew-assistant/server/internal/ollama"
	"brew-assistant/server/internal/rag"
)

// Server holds the handlers' dependencies.
type Server struct {
	Cfg       *config.Config
	Chats     *chats.Store
	Knowledge *knowledge.Store
	Ollama    *ollama.Client
	Engine    *rag.Engine
	Jobs      *JobManager
	WebFS     fs.FS
	Logger    *log.Logger
}

// New builds a Server from its dependencies.
func New(cfg *config.Config, chatStore *chats.Store, know *knowledge.Store, oc *ollama.Client, engine *rag.Engine, webFS fs.FS, logger *log.Logger) *Server {
	if logger == nil {
		logger = log.Default()
	}
	return &Server{
		Cfg:       cfg,
		Chats:     chatStore,
		Knowledge: know,
		Ollama:    oc,
		Engine:    engine,
		Jobs:      NewJobManager(),
		WebFS:     webFS,
		Logger:    logger,
	}
}

// Handler returns the complete HTTP handler with middleware.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/health", s.handleHealth)
	mux.HandleFunc("GET /api/bootstrap", s.handleBootstrap)
	mux.HandleFunc("POST /api/chat", s.handleChat)
	mux.HandleFunc("GET /api/chats", s.handleListChats)
	mux.HandleFunc("GET /api/chats/{id}", s.handleGetChat)
	mux.HandleFunc("DELETE /api/chats/{id}", s.handleDeleteChat)
	mux.HandleFunc("POST /api/ingest", s.handleStartIngest)
	mux.HandleFunc("GET /api/ingest/{jobId}", s.handleIngestStatus)
	mux.HandleFunc("/", s.handleStatic)
	var h http.Handler = mux
	h = sameOriginMiddleware(h)
	h = securityHeadersMiddleware(h)
	return h
}

func securityHeadersMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Referrer-Policy", "same-origin")
		w.Header().Set("X-Frame-Options", "DENY")
		next.ServeHTTP(w, r)
	})
}

// sameOriginMiddleware rejects cross-origin state-changing requests. Same-origin
// serving needs no CORS; development uses the Vite proxy (same browser origin).
func sameOriginMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodGet, http.MethodHead, http.MethodOptions:
			next.ServeHTTP(w, r)
			return
		}
		if site := r.Header.Get("Sec-Fetch-Site"); site == "cross-site" {
			writeError(w, http.StatusForbidden, "cross_origin_forbidden", "cross-origin state-changing requests are not allowed")
			return
		}
		if origin := r.Header.Get("Origin"); origin != "" {
			u, err := url.Parse(origin)
			if err != nil || u.Host == "" || !strings.EqualFold(u.Host, r.Host) {
				writeError(w, http.StatusForbidden, "cross_origin_forbidden", "cross-origin state-changing requests are not allowed")
				return
			}
		}
		next.ServeHTTP(w, r)
	})
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	if v == nil {
		return
	}
	_ = json.NewEncoder(w).Encode(v)
}

func writeError(w http.ResponseWriter, status int, code, message string) {
	writeJSON(w, status, map[string]string{"code": code, "message": message})
}

func decodeJSONBody(w http.ResponseWriter, r *http.Request, dst any) error {
	r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
	dec := json.NewDecoder(r.Body)
	if err := dec.Decode(dst); err != nil {
		if errors.Is(err, io.EOF) {
			return errors.New("request body is required")
		}
		return err
	}
	return nil
}

func parseID(r *http.Request, name string) (int64, bool) {
	id, err := strconv.ParseInt(r.PathValue(name), 10, 64)
	if err != nil || id <= 0 {
		return 0, false
	}
	return id, true
}

func (s *Server) handleHealth(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
}

// ---- Static SPA ----------------------------------------------------------

func (s *Server) handleStatic(w http.ResponseWriter, r *http.Request) {
	if strings.HasPrefix(r.URL.Path, "/api/") || r.URL.Path == "/api" {
		writeError(w, http.StatusNotFound, "not_found", "unknown API endpoint")
		return
	}
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		writeError(w, http.StatusMethodNotAllowed, "method_not_allowed", "method not allowed")
		return
	}
	if s.WebFS == nil {
		http.NotFound(w, r)
		return
	}
	clean := path.Clean("/" + r.URL.Path)
	rel := strings.TrimPrefix(clean, "/")
	if rel == "" {
		rel = "index.html"
	}
	if info, err := fs.Stat(s.WebFS, rel); err == nil && !info.IsDir() {
		s.serveWebFile(w, r, rel)
		return
	}
	// SPA fallback for client-side routes; missing assets stay 404.
	if strings.HasPrefix(rel, "assets/") || path.Ext(rel) != "" {
		http.NotFound(w, r)
		return
	}
	s.serveWebFile(w, r, "index.html")
}

func (s *Server) serveWebFile(w http.ResponseWriter, r *http.Request, rel string) {
	data, err := fs.ReadFile(s.WebFS, rel)
	if err != nil {
		writeError(w, http.StatusServiceUnavailable, "frontend_not_built", "frontend assets are not built; run the web build")
		return
	}
	if rel == "index.html" {
		w.Header().Set("Cache-Control", "no-cache")
	} else if strings.HasPrefix(rel, "assets/") {
		w.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
	}
	w.Header().Set("Content-Type", contentTypeFor(rel))
	if r.Method == http.MethodHead {
		w.WriteHeader(http.StatusOK)
		return
	}
	_, _ = w.Write(data)
}

func contentTypeFor(rel string) string {
	switch strings.ToLower(path.Ext(rel)) {
	case ".html":
		return "text/html; charset=utf-8"
	case ".js", ".mjs":
		return "text/javascript; charset=utf-8"
	case ".css":
		return "text/css; charset=utf-8"
	case ".json", ".map":
		return "application/json; charset=utf-8"
	case ".svg":
		return "image/svg+xml"
	case ".png":
		return "image/png"
	case ".jpg", ".jpeg":
		return "image/jpeg"
	case ".webp":
		return "image/webp"
	case ".ico":
		return "image/x-icon"
	case ".woff2":
		return "font/woff2"
	case ".txt":
		return "text/plain; charset=utf-8"
	default:
		return "application/octet-stream"
	}
}
