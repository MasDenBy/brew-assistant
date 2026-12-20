package api

import (
	"net/http"
	"time"

	"brew-assistant/server/internal/knowledge"
)

var typeOrder = []string{"style", "bjcp_style", "hop", "malt", "yeast", "recipe", "table", "ingredient"}

var typeLabels = map[string]string{
	"style":      "Style guidelines (BA + repo)",
	"bjcp_style": "BJCP guidelines",
	"hop":        "Hops",
	"malt":       "Malts",
	"yeast":      "Yeasts",
	"recipe":     "Recipes",
	"table":      "Reference tables",
	"ingredient": "Other ingredients",
}

type modelInfo struct {
	Name        string  `json:"name"`
	Installed   bool    `json:"installed"`
	IsDefault   bool    `json:"is_default"`
	Temperature float64 `json:"temperature"`
	NumCtx      int     `json:"num_ctx"`
	Reasoning   bool    `json:"reasoning"`
}

type scopeInfo struct {
	Type  string `json:"type"`
	Label string `json:"label"`
	Count int    `json:"count"`
}

type bootstrapResponse struct {
	DefaultModel    string           `json:"default_model"`
	Models          []modelInfo      `json:"models"`
	OllamaReachable bool             `json:"ollama_reachable"`
	Temperature     float64          `json:"temperature"`
	TopK            int              `json:"top_k"`
	NumCtx          int              `json:"num_ctx"`
	MaxHistoryTurns int              `json:"max_history_turns"`
	Scopes          []scopeInfo      `json:"scopes"`
	Knowledge       knowledge.Status `json:"knowledge"`
	Features        map[string]bool  `json:"features"`
}

func (s *Server) handleBootstrap(w http.ResponseWriter, r *http.Request) {
	installed, err := s.Ollama.TagsWithTimeout(r.Context(), 2*time.Second)
	reachable := err == nil
	if installed == nil {
		installed = []string{}
	}
	installedSet := map[string]bool{}
	for _, name := range installed {
		installedSet[name] = true
	}
	candidates := s.Cfg.ModelCandidates(installed)
	models := make([]modelInfo, 0, len(candidates))
	for _, name := range candidates {
		st := s.Cfg.Settings(name)
		models = append(models, modelInfo{
			Name:        name,
			Installed:   installedSet[name],
			IsDefault:   name == s.Cfg.Model,
			Temperature: st.Temperature,
			NumCtx:      st.NumCtx,
			Reasoning:   st.Reasoning,
		})
	}
	status, kerr := s.Knowledge.Status()
	if kerr != nil {
		status.Ready = false
		status.Reason = kerr.Error()
	}
	scopes := buildScopes(status.TypeCounts)
	defaultSettings := s.Cfg.Settings(s.Cfg.Model)
	resp := bootstrapResponse{
		DefaultModel:    s.Cfg.Model,
		Models:          models,
		OllamaReachable: reachable,
		Temperature:     defaultSettings.Temperature,
		TopK:            s.Cfg.TopK,
		NumCtx:          defaultSettings.NumCtx,
		MaxHistoryTurns: s.Cfg.MaxHistoryTurns,
		Scopes:          scopes,
		Knowledge:       status,
		Features: map[string]bool{
			"personal": false,
			"import":   false,
			"tools":    false,
		},
	}
	writeJSON(w, http.StatusOK, resp)
}

func buildScopes(counts map[string]int) []scopeInfo {
	scopes := []scopeInfo{}
	seen := map[string]bool{}
	for _, typ := range typeOrder {
		if n, ok := counts[typ]; ok && n > 0 {
			scopes = append(scopes, scopeInfo{Type: typ, Label: labelFor(typ), Count: n})
			seen[typ] = true
		}
	}
	var rest []string
	for typ := range counts {
		if !seen[typ] {
			rest = append(rest, typ)
		}
	}
	for i := 1; i < len(rest); i++ {
		for j := i; j > 0 && rest[j] < rest[j-1]; j-- {
			rest[j], rest[j-1] = rest[j-1], rest[j]
		}
	}
	for _, typ := range rest {
		if counts[typ] > 0 {
			scopes = append(scopes, scopeInfo{Type: typ, Label: labelFor(typ), Count: counts[typ]})
		}
	}
	return scopes
}

func labelFor(typ string) string {
	if l, ok := typeLabels[typ]; ok {
		return l
	}
	// title-case underscore labels for unknown future types
	parts := []rune{}
	upperNext := true
	for _, ru := range typ {
		if ru == '_' {
			parts = append(parts, ' ')
			upperNext = true
			continue
		}
		if upperNext && ru >= 'a' && ru <= 'z' {
			ru = ru - 'a' + 'A'
		}
		upperNext = false
		parts = append(parts, ru)
	}
	return string(parts)
}
