package rag

import (
	_ "embed"
	"fmt"
	"strings"
	"unicode/utf8"

	"brew-assistant/server/internal/knowledge"
	"brew-assistant/server/internal/ollama"
)

// SystemPrompt is the public-path system prompt, generated from the Python
// reference prompt to keep the public path byte-identical.
//
//go:embed prompts/system_prompt.txt
var SystemPrompt string

// HumanTurnPrefix/Suffix are the exact wrapping used by rag._build_messages
// (public path, no personal data / pasted recipe).
const humanTurnFormat = "Context documents:\n%s\n\nQuestion: %s\n\nRemember: cite each document at most once per paragraph/list."

// HistoryTurn is one prior (role, content) turn sent to the model.
type HistoryTurn struct {
	Role    string
	Content string
}

// Source is the API/UI sources-panel entry shape (docs_to_sources).
type Source struct {
	Source    string  `json:"source"`
	Type      string  `json:"type"`
	Title     string  `json:"title"`
	Guideline *string `json:"guideline"`
	Content   string  `json:"content"`
}

// GuidelineOf derives BJCP/BA from the collector namespace (first path
// segment of the source).
func GuidelineOf(source string) *string {
	norm := strings.ReplaceAll(source, "\\", "/")
	first := strings.ToLower(strings.SplitN(norm, "/", 2)[0])
	switch first {
	case "bjcp":
		v := "BJCP"
		return &v
	case "ba":
		v := "BA"
		return &v
	default:
		return nil
	}
}

func normSource(source string) string {
	return strings.ReplaceAll(source, "\\", "/")
}

// FormatContext renders retrieved chunks as numbered prompt blocks.
func FormatContext(docs []knowledge.Chunk) string {
	if len(docs) == 0 {
		return "(no relevant documents retrieved)"
	}
	blocks := make([]string, 0, len(docs))
	for i, d := range docs {
		src := normSource(d.Source)
		dtype := d.Type
		if dtype == "" {
			dtype = "?"
		}
		label := ""
		if g := GuidelineOf(src); g != nil {
			label = ", guideline: " + *g
		}
		blocks = append(blocks, fmt.Sprintf("[%d] source: %s (type: %s%s)\n%s", i+1, src, dtype, label, d.Content))
	}
	return strings.Join(blocks, "\n\n")
}

// DocsToSources converts chunks to the UI sources shape.
func DocsToSources(docs []knowledge.Chunk) []Source {
	out := make([]Source, 0, len(docs))
	for _, d := range docs {
		out = append(out, Source{
			Source:    normSource(d.Source),
			Type:      orQuestionMark(d.Type),
			Title:     orQuestionMark(d.Title),
			Guideline: GuidelineOf(d.Source),
			Content:   d.Content,
		})
	}
	return out
}

func orQuestionMark(v string) string {
	if v == "" {
		return "?"
	}
	return v
}

func estimateTokens(text string) int {
	return utf8.RuneCountInString(text) / 4
}

// TrimHistory returns the largest suffix of history that fits the context
// window, mirroring rag.trim_history for the public path.
func TrimHistory(history []HistoryTurn, contextText, question string, numCtx, reservedResponseTokens, maxHistoryTurns int) []HistoryTurn {
	if maxHistoryTurns > 0 && len(history) > maxHistoryTurns {
		history = history[len(history)-maxHistoryTurns:]
	}
	if len(history) == 0 {
		return nil
	}
	fixed := estimateTokens(SystemPrompt) + estimateTokens(contextText) + estimateTokens(question) + reservedResponseTokens
	budget := numCtx - fixed
	if budget < 0 {
		budget = 0
	}
	kept := make([]HistoryTurn, 0, len(history))
	used := 0
	for i := len(history) - 1; i >= 0; i-- {
		cost := estimateTokens(history[i].Content)
		if used+cost > budget && len(kept) > 0 {
			break
		}
		kept = append(kept, history[i])
		used += cost
	}
	// reverse
	for i, j := 0, len(kept)-1; i < j; i, j = i+1, j-1 {
		kept[i], kept[j] = kept[j], kept[i]
	}
	return kept
}

// BuildMessages builds the Ollama chat message list for the public path.
// It is byte-identical to rag._build_messages when personal_text/recipe_text/
// extra_rules are absent.
func BuildMessages(question string, history []HistoryTurn, docs []knowledge.Chunk, numCtx, reservedResponseTokens, maxHistoryTurns int) []ollama.Message {
	contextText := FormatContext(docs)
	trimmed := TrimHistory(history, contextText, question, numCtx, reservedResponseTokens, maxHistoryTurns)
	messages := make([]ollama.Message, 0, len(trimmed)+2)
	messages = append(messages, ollama.Message{Role: "system", Content: SystemPrompt})
	for _, turn := range trimmed {
		role := "user"
		if turn.Role == "assistant" {
			role = "assistant"
		} else if turn.Role != "user" {
			// Python maps any non-user to AIMessage.
			role = "assistant"
		}
		messages = append(messages, ollama.Message{Role: role, Content: turn.Content})
	}
	human := fmt.Sprintf(humanTurnFormat, contextText, question)
	messages = append(messages, ollama.Message{Role: "user", Content: human})
	return messages
}
