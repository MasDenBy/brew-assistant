package api

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"strings"
	"unicode"

	"brew-assistant/server/internal/chats"
	"brew-assistant/server/internal/knowledge"
	"brew-assistant/server/internal/rag"
)

type chatRequest struct {
	ClientTurnID   string   `json:"client_turn_id"`
	ConversationID *int64   `json:"conversation_id"`
	Question       string   `json:"question"`
	Model          string   `json:"model"`
	Temperature    *float64 `json:"temperature"`
	TopK           *int     `json:"top_k"`
	Scope          []string `json:"scope"`
}

type canonicalChatRequest struct {
	Question    string   `json:"question"`
	Model       string   `json:"model"`
	Temperature float64  `json:"temperature"`
	TopK        int      `json:"top_k"`
	Scope       []string `json:"scope"`
	Mode        string   `json:"mode"`
}

func requestHash(c canonicalChatRequest) (string, error) {
	data, err := json.Marshal(c)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:]), nil
}

var errClientGone = errors.New("client connection closed")

type sseWriter struct {
	w http.ResponseWriter
	f http.Flusher
}

func (s *sseWriter) Event(event string, payload any) error {
	data, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	if _, err := fmt.Fprintf(s.w, "event: %s\ndata: %s\n\n", event, data); err != nil {
		return err
	}
	s.f.Flush()
	return nil
}

func validClientTurnID(id string) bool {
	if id == "" || len(id) > 128 || strings.TrimSpace(id) == "" {
		return false
	}
	for _, ru := range id {
		if ru < 0x20 || ru == 0x7f || unicode.IsSpace(ru) {
			return false
		}
	}
	return true
}

func (s *Server) handleChat(w http.ResponseWriter, r *http.Request) {
	var req chatRequest
	if err := decodeJSONBody(w, r, &req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_request", "invalid JSON body: "+err.Error())
		return
	}
	if !validClientTurnID(req.ClientTurnID) {
		writeError(w, http.StatusBadRequest, "invalid_client_turn_id", "client_turn_id is required: non-empty opaque id, at most 128 characters, no whitespace")
		return
	}
	question := strings.TrimSpace(req.Question)
	if question == "" {
		writeError(w, http.StatusBadRequest, "invalid_request", "question is required")
		return
	}
	if len(question) > 100000 {
		writeError(w, http.StatusBadRequest, "invalid_request", "question is too long")
		return
	}
	if req.ConversationID != nil && *req.ConversationID <= 0 {
		writeError(w, http.StatusBadRequest, "invalid_request", "conversation_id must be a positive integer")
		return
	}
	model := strings.TrimSpace(req.Model)
	if model == "" {
		model = s.Cfg.Model
	}
	if len(model) > 200 {
		writeError(w, http.StatusBadRequest, "invalid_request", "model name is too long")
		return
	}
	settings := s.Cfg.Settings(model)
	temperature := settings.Temperature
	if req.Temperature != nil {
		temperature = *req.Temperature
		if math.IsNaN(temperature) || math.IsInf(temperature, 0) || temperature < 0 || temperature > 1 {
			writeError(w, http.StatusBadRequest, "invalid_request", "temperature must be between 0 and 1")
			return
		}
	}
	topK := s.Cfg.TopK
	if req.TopK != nil {
		topK = *req.TopK
		if topK < 1 || topK > 50 {
			writeError(w, http.StatusBadRequest, "invalid_request", "top_k must be between 1 and 50")
			return
		}
	}
	scope := rag.NormalizeScope(req.Scope)

	hash, err := requestHash(canonicalChatRequest{
		Question:    question,
		Model:       model,
		Temperature: temperature,
		TopK:        topK,
		Scope:       scope,
		Mode:        "public",
	})
	if err != nil {
		writeError(w, http.StatusInternalServerError, "internal_error", err.Error())
		return
	}

	start, err := s.Chats.StartTurn(req.ClientTurnID, hash, question, req.ConversationID)
	if err != nil {
		switch {
		case errors.Is(err, chats.ErrIdempotencyConflict):
			writeError(w, http.StatusConflict, "idempotency_conflict", "client_turn_id was already used for a different request")
		case errors.Is(err, chats.ErrTurnInProgress):
			writeError(w, http.StatusConflict, "turn_in_progress", "this turn is already running")
		case errors.Is(err, chats.ErrConversationBusy):
			writeError(w, http.StatusConflict, "conversation_busy", "this conversation already has an active generation")
		case errors.Is(err, chats.ErrConversationNotFound):
			writeError(w, http.StatusNotFound, "conversation_not_found", "conversation not found")
		default:
			writeError(w, http.StatusInternalServerError, "chat_store_error", err.Error())
		}
		return
	}

	flusher, ok := w.(http.Flusher)
	if !ok {
		writeError(w, http.StatusInternalServerError, "streaming_unsupported", "response writer does not support streaming")
		return
	}
	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache, no-transform")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)
	flusher.Flush()
	sse := &sseWriter{w: w, f: flusher}

	startPayload := map[string]any{
		"conversation_id":   start.Conversation.ID,
		"user_message_id":   start.Turn.UserMessageID,
		"assistant_turn_id": start.Turn.AssistantTurnID(),
		"replayed":          start.Replayed,
	}

	if start.Replayed {
		if err := sse.Event("start", startPayload); err != nil {
			return
		}
		session := map[string]any{"tools_degraded": false}
		_ = sse.Event("done", map[string]any{
			"conversation": start.Conversation,
			"message":      start.AssistantMessage,
			"draft_id":     start.Conversation.DraftID,
			"session":      session,
		})
		return
	}

	clientTurnID := req.ClientTurnID

	if err := sse.Event("start", startPayload); err != nil {
		s.failTurnSilently(clientTurnID, "cancelled", "client_disconnected")
		return
	}

	// Prior history = stored messages before the current user message.
	storedMessages, err := s.Chats.GetMessages(start.Conversation.ID)
	if err != nil {
		s.failTurnWithError(sse, clientTurnID, "failed", "chat_store_error", err.Error(), true)
		return
	}
	var history []rag.HistoryTurn
	for _, m := range storedMessages {
		if m.ID >= start.Turn.UserMessageID {
			continue
		}
		history = append(history, rag.HistoryTurn{Role: m.Role, Content: m.Content})
	}

	// Retrieve.
	ctx := r.Context()
	docs, err := s.Engine.Retrieve(ctx, question, topK, scope)
	if err != nil {
		if ctx.Err() != nil || errors.Is(err, context.Canceled) {
			s.failTurnSilently(clientTurnID, "cancelled", "client_disconnected")
			return
		}
		code := "retrieval_failed"
		retryable := true
		if errors.Is(err, knowledge.ErrNoKnowledge) {
			code = "knowledge_not_ingested"
		} else {
			var mismatch *knowledge.MetadataMismatchError
			if errors.As(err, &mismatch) {
				code = "knowledge_metadata_mismatch"
			}
		}
		s.failTurnWithError(sse, clientTurnID, "failed", code, err.Error(), retryable)
		return
	}

	sources := rag.DocsToSources(docs)
	if err := sse.Event("sources", map[string]any{"revision": 1, "sources": sources}); err != nil {
		s.failTurnSilently(clientTurnID, "cancelled", "client_disconnected")
		return
	}

	numCtx, reserved, maxTurns := s.Cfg.HistoryBudget(model)
	messages := rag.BuildMessages(question, history, docs, numCtx, reserved, maxTurns)

	raw, err := s.Engine.StreamGeneration(ctx, model, temperature, messages, func(text string) error {
		if err := sse.Event("delta", map[string]any{"text": text}); err != nil {
			return errClientGone
		}
		return nil
	})
	if err != nil {
		if errors.Is(err, errClientGone) || ctx.Err() != nil || errors.Is(err, context.Canceled) {
			s.failTurnSilently(clientTurnID, "cancelled", "client_disconnected")
			return
		}
		s.failTurnWithError(sse, clientTurnID, "failed", "generation_failed", err.Error(), true)
		return
	}

	finalText := rag.FinalizeAnswer(raw)
	refused := rag.IsRefusal(finalText)
	storedScope := scope
	if storedScope == nil {
		storedScope = []string{}
	}
	extras := map[string]any{
		"sources":          sources,
		"scope":            storedScope,
		"model":            model,
		"temperature":      temperature,
		"refused":          refused,
		"personal_records": []any{},
		"personal_caption": nil,
		"applied_changes":  []any{},
	}
	assistantMsg, conv, err := s.Chats.CompleteTurn(clientTurnID, chats.Message{
		Role:    "assistant",
		Content: finalText,
		Extras:  extras,
	})
	if err != nil {
		s.failTurnSilently(clientTurnID, "failed", "persistence_failed")
		_ = sse.Event("error", map[string]any{
			"code":      "persistence_failed",
			"message":   "the answer could not be saved: " + err.Error(),
			"retryable": true,
		})
		return
	}
	session := map[string]any{"tools_degraded": false}
	_ = sse.Event("done", map[string]any{
		"conversation": conv,
		"message":      assistantMsg,
		"draft_id":     conv.DraftID,
		"session":      session,
	})
}

func (s *Server) failTurnSilently(clientTurnID, status, code string) {
	if err := s.Chats.FailTurn(clientTurnID, status, code); err != nil && s.Logger != nil {
		s.Logger.Printf("chat turn %s: failed to mark %s: %v", clientTurnID, status, err)
	}
}

func (s *Server) failTurnWithError(sse *sseWriter, clientTurnID, status, code, message string, retryable bool) {
	if err := s.Chats.FailTurn(clientTurnID, status, code); err != nil && s.Logger != nil {
		s.Logger.Printf("chat turn %s: failed to mark %s: %v", clientTurnID, status, err)
	}
	_ = sse.Event("error", map[string]any{
		"code":      code,
		"message":   message,
		"retryable": retryable,
	})
}
