package api

import (
	"net/http"
)

func (s *Server) handleListChats(w http.ResponseWriter, r *http.Request) {
	conversations := s.Chats.ListConversations(50)
	writeJSON(w, http.StatusOK, map[string]any{"conversations": conversations})
}

func (s *Server) handleGetChat(w http.ResponseWriter, r *http.Request) {
	id, ok := parseID(r, "id")
	if !ok {
		writeError(w, http.StatusBadRequest, "invalid_request", "invalid conversation id")
		return
	}
	conv, found, err := s.Chats.GetConversation(id)
	if err != nil {
		writeError(w, http.StatusInternalServerError, "chat_store_error", err.Error())
		return
	}
	if !found {
		writeError(w, http.StatusNotFound, "conversation_not_found", "conversation not found")
		return
	}
	messages, err := s.Chats.GetMessages(id)
	if err != nil {
		writeError(w, http.StatusInternalServerError, "chat_store_error", err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"conversation": conv,
		"messages":     messages,
	})
}

func (s *Server) handleDeleteChat(w http.ResponseWriter, r *http.Request) {
	id, ok := parseID(r, "id")
	if !ok {
		writeError(w, http.StatusBadRequest, "invalid_request", "invalid conversation id")
		return
	}
	deleted, err := s.Chats.DeleteConversation(id)
	if err != nil {
		writeError(w, http.StatusInternalServerError, "chat_store_error", err.Error())
		return
	}
	if !deleted {
		writeError(w, http.StatusNotFound, "conversation_not_found", "conversation not found")
		return
	}
	w.WriteHeader(http.StatusNoContent)
}
