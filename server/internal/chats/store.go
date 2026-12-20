// Package chats is the Go chat-history store over the existing chats.db
// schema (conversations + messages) plus the additive chat_turns table for
// idempotent streaming turns.
package chats

import (
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"
)

const MaxTitleChars = 60

// Sentinel errors for the POST /api/chat turn state machine.
var (
	ErrIdempotencyConflict  = errors.New("idempotency_conflict")
	ErrTurnInProgress       = errors.New("turn_in_progress")
	ErrConversationBusy     = errors.New("conversation_busy")
	ErrConversationNotFound = errors.New("conversation_not_found")
	ErrTurnNotFound         = errors.New("turn_not_found")
	ErrTurnNotRunning       = errors.New("turn_not_running")
)

// Conversation is the sidebar/history row shape (matches chat_store.py's
// list_conversations dicts).
type Conversation struct {
	ID        int64  `json:"id"`
	Title     string `json:"title"`
	UpdatedAt string `json:"updated_at"`
	DraftID   *int64 `json:"draft_id"`
}

// Message is a persisted chat message. Extras mirror the Python
// st.session_state.messages shape and are stored in payload_json.
type Message struct {
	ID      int64
	Role    string
	Content string
	Extras  map[string]any
}

// MarshalJSON merges id/role/content with the stored assistant extras.
func (m Message) MarshalJSON() ([]byte, error) {
	out := make(map[string]any, len(m.Extras)+3)
	for k, v := range m.Extras {
		out[k] = v
	}
	out["role"] = m.Role
	out["content"] = m.Content
	if m.ID > 0 {
		out["id"] = m.ID
	}
	return json.Marshal(out)
}

// Turn is one chat_turns row.
type Turn struct {
	ClientTurnID       string
	ConversationID     int64
	UserMessageID      int64
	AssistantMessageID *int64
	RequestHash        string
	Status             string
	Attempts           int
	ErrorCode          *string
	CreatedAt          string
	UpdatedAt          string
}

// AssistantTurnID is a stable identifier for this turn attempt's assistant
// stream (derived from the opaque client turn ID and attempt number, so a
// completed replay reports the same value without an extra column).
func (t Turn) AssistantTurnID() string {
	return fmt.Sprintf("%s#%d", t.ClientTurnID, t.Attempts)
}

// StartResult is the outcome of StartTurn.
type StartResult struct {
	Turn             Turn
	Conversation     Conversation
	Replayed         bool
	AssistantMessage *Message
}

// Store wraps chats.db.
type Store struct {
	path string
	db   *sql.DB
	mu   sync.Mutex
}

const chatsSchema = `
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS conversations(
  id INTEGER PRIMARY KEY,
  created_at TEXT,
  updated_at TEXT,
  title TEXT,
  draft_id INTEGER
);

CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  payload_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation
  ON messages(conversation_id, id);

CREATE TABLE IF NOT EXISTS chat_turns (
  client_turn_id       TEXT PRIMARY KEY,
  conversation_id      INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  user_message_id      INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  assistant_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  request_hash         TEXT NOT NULL,
  status               TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed', 'cancelled')),
  attempts             INTEGER NOT NULL DEFAULT 1,
  error_code           TEXT,
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_turns_conversation
  ON chat_turns(conversation_id, created_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_turns_one_running
  ON chat_turns(conversation_id) WHERE status = 'running';
`

// Open opens (creating if needed) chats.db, applies the additive schema and
// marks stale running turns failed (single local server process assumption).
func Open(path string) (*Store, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Dir(abs), 0o755); err != nil {
		return nil, fmt.Errorf("create chat db dir: %w", err)
	}
	db, err := sql.Open("sqlite", abs)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	for _, pragma := range []string{
		`PRAGMA journal_mode=WAL`,
		`PRAGMA busy_timeout=5000`,
		`PRAGMA foreign_keys=ON`,
	} {
		if _, err := db.Exec(pragma); err != nil {
			db.Close()
			return nil, fmt.Errorf("chat db %s: %w", pragma, err)
		}
	}
	if _, err := db.Exec(chatsSchema); err != nil {
		db.Close()
		return nil, fmt.Errorf("init chats schema: %w", err)
	}
	// Additive Go migration stamp (kept separate from Python's meta.schema_version).
	if _, err := db.Exec(`PRAGMA user_version = 1`); err != nil {
		db.Close()
		return nil, err
	}
	s := &Store{path: abs, db: db}
	if err := s.RecoverInterrupted(); err != nil {
		db.Close()
		return nil, err
	}
	return s, nil
}

// Close closes the database.
func (s *Store) Close() error { return s.db.Close() }

// Path returns the resolved database path.
func (s *Store) Path() string { return s.path }

func nowISO() string {
	return time.Now().UTC().Format(time.RFC3339Nano)
}

func titleFrom(content string) string {
	text := strings.Join(strings.Fields(content), " ")
	runes := []rune(text)
	if len(runes) > MaxTitleChars {
		cut := strings.TrimRight(string(runes[:MaxTitleChars-1]), " \t\r\n")
		text = cut + "…"
	}
	if text == "" {
		return "Untitled chat"
	}
	return text
}

// RecoverInterrupted marks stale running turns failed with error_code
// 'interrupted'. Called at server startup.
func (s *Store) RecoverInterrupted() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	_, err := s.db.Exec(
		`UPDATE chat_turns SET status='failed', error_code='interrupted', updated_at=? WHERE status='running'`,
		nowISO(),
	)
	return err
}

// ListConversations returns recent conversations newest first. Any store
// failure degrades to an empty list, matching chat_store.list_conversations.
func (s *Store) ListConversations(limit int) []Conversation {
	if limit <= 0 {
		limit = 50
	}
	rows, err := s.db.Query(
		`SELECT id, COALESCE(NULLIF(title, ''), 'Untitled chat'), COALESCE(updated_at, ''), draft_id
		 FROM conversations ORDER BY updated_at DESC, id DESC LIMIT ?`, limit,
	)
	if err != nil {
		return []Conversation{}
	}
	defer rows.Close()
	out := []Conversation{}
	for rows.Next() {
		var c Conversation
		var draft sql.NullInt64
		if err := rows.Scan(&c.ID, &c.Title, &c.UpdatedAt, &draft); err != nil {
			return []Conversation{}
		}
		if draft.Valid {
			v := draft.Int64
			c.DraftID = &v
		}
		out = append(out, c)
	}
	if rows.Err() != nil {
		return []Conversation{}
	}
	return out
}

type queryer interface {
	QueryRow(query string, args ...any) *sql.Row
}

func getConversation(q queryer, id int64) (Conversation, bool, error) {
	var c Conversation
	var title sql.NullString
	var updated sql.NullString
	var draft sql.NullInt64
	err := q.QueryRow(
		`SELECT id, title, updated_at, draft_id FROM conversations WHERE id=?`, id,
	).Scan(&c.ID, &title, &updated, &draft)
	if errors.Is(err, sql.ErrNoRows) {
		return Conversation{}, false, nil
	}
	if err != nil {
		return Conversation{}, false, err
	}
	c.Title = title.String
	if c.Title == "" {
		c.Title = "Untitled chat"
	}
	c.UpdatedAt = updated.String
	if draft.Valid {
		v := draft.Int64
		c.DraftID = &v
	}
	return c, true, nil
}

// GetConversation returns one conversation row.
func (s *Store) GetConversation(id int64) (Conversation, bool, error) {
	return getConversation(s.db, id)
}

// GetMessages returns all messages of a conversation in chat order, merging
// payload_json extras back into each message.
func (s *Store) GetMessages(conversationID int64) ([]Message, error) {
	rows, err := s.db.Query(
		`SELECT id, role, content, payload_json FROM messages WHERE conversation_id=? ORDER BY id`,
		conversationID,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	messages := []Message{}
	for rows.Next() {
		var m Message
		var payload sql.NullString
		if err := rows.Scan(&m.ID, &m.Role, &m.Content, &payload); err != nil {
			return nil, err
		}
		if payload.Valid && strings.TrimSpace(payload.String) != "" && payload.String != "null" {
			if err := json.Unmarshal([]byte(payload.String), &m.Extras); err != nil {
				return nil, fmt.Errorf("corrupt payload_json in message %d: %w", m.ID, err)
			}
		}
		messages = append(messages, m)
	}
	return messages, rows.Err()
}

// DeleteConversation hard-deletes a conversation (messages and turns cascade).
func (s *Store) DeleteConversation(id int64) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.db.Exec(`DELETE FROM conversations WHERE id=?`, id)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

func scanTurn(row interface{ Scan(...any) error }) (Turn, error) {
	var t Turn
	var assistantID sql.NullInt64
	var errorCode sql.NullString
	err := row.Scan(
		&t.ClientTurnID, &t.ConversationID, &t.UserMessageID, &assistantID,
		&t.RequestHash, &t.Status, &t.Attempts, &errorCode, &t.CreatedAt, &t.UpdatedAt,
	)
	if err != nil {
		return Turn{}, err
	}
	if assistantID.Valid {
		v := assistantID.Int64
		t.AssistantMessageID = &v
	}
	if errorCode.Valid {
		v := errorCode.String
		t.ErrorCode = &v
	}
	return t, nil
}

const turnColumns = `client_turn_id, conversation_id, user_message_id, assistant_message_id,
	request_hash, status, attempts, error_code, created_at, updated_at`

// GetTurn returns one turn row.
func (s *Store) GetTurn(clientTurnID string) (Turn, bool, error) {
	t, err := scanTurn(s.db.QueryRow(`SELECT `+turnColumns+` FROM chat_turns WHERE client_turn_id=?`, clientTurnID))
	if errors.Is(err, sql.ErrNoRows) {
		return Turn{}, false, nil
	}
	if err != nil {
		return Turn{}, false, err
	}
	return t, true, nil
}

func hasRunningTurn(q interface {
	QueryRow(string, ...any) *sql.Row
}, conversationID int64, excludeClientTurnID string) (bool, error) {
	var one int
	err := q.QueryRow(
		`SELECT 1 FROM chat_turns WHERE conversation_id=? AND status='running' AND client_turn_id<>? LIMIT 1`,
		conversationID, excludeClientTurnID,
	).Scan(&one)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, nil
}

// StartTurn implements the POST /api/chat idempotency state machine:
//   - no row: lazily create conversation (if needed), insert user message and
//     running turn in one transaction;
//   - running: ErrTurnInProgress;
//   - completed: replay stored assistant message;
//   - failed/cancelled with matching hash: reclaim as running, attempts+1,
//     reuse the existing user message.
func (s *Store) StartTurn(clientTurnID, requestHash, question string, explicitConversationID *int64) (StartResult, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	tx, err := s.db.Begin()
	if err != nil {
		return StartResult{}, err
	}
	defer tx.Rollback()

	existing, err := scanTurn(tx.QueryRow(
		`SELECT `+turnColumns+` FROM chat_turns WHERE client_turn_id=?`, clientTurnID,
	))
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return StartResult{}, err
	}
	if err == nil {
		if existing.RequestHash != requestHash {
			return StartResult{}, ErrIdempotencyConflict
		}
		if explicitConversationID != nil && *explicitConversationID != existing.ConversationID {
			return StartResult{}, ErrIdempotencyConflict
		}
		switch existing.Status {
		case "running":
			return StartResult{}, ErrTurnInProgress
		case "completed":
			conv, ok, err := getConversation(tx, existing.ConversationID)
			if err != nil {
				return StartResult{}, err
			}
			if !ok {
				return StartResult{}, ErrConversationNotFound
			}
			if existing.AssistantMessageID == nil {
				return StartResult{}, fmt.Errorf("completed turn %s has no assistant message", existing.ClientTurnID)
			}
			msg, err := getMessageByID(tx, *existing.AssistantMessageID)
			if err != nil {
				return StartResult{}, err
			}
			if msg == nil {
				return StartResult{}, fmt.Errorf("completed turn %s assistant message missing", existing.ClientTurnID)
			}
			if err := tx.Commit(); err != nil {
				return StartResult{}, err
			}
			return StartResult{Turn: existing, Conversation: conv, Replayed: true, AssistantMessage: msg}, nil
		case "failed", "cancelled":
			busy, err := hasRunningTurn(tx, existing.ConversationID, existing.ClientTurnID)
			if err != nil {
				return StartResult{}, err
			}
			if busy {
				return StartResult{}, ErrConversationBusy
			}
			now := nowISO()
			res, err := tx.Exec(
				`UPDATE chat_turns SET status='running', attempts=attempts+1, error_code=NULL, updated_at=?
				 WHERE client_turn_id=? AND status IN ('failed', 'cancelled')`,
				now, existing.ClientTurnID,
			)
			if err != nil {
				return StartResult{}, mapTurnDBError(err)
			}
			if n, _ := res.RowsAffected(); n != 1 {
				return StartResult{}, ErrTurnInProgress
			}
			existing.Status = "running"
			existing.Attempts++
			existing.ErrorCode = nil
			existing.UpdatedAt = now
			conv, ok, err := getConversation(tx, existing.ConversationID)
			if err != nil {
				return StartResult{}, err
			}
			if !ok {
				return StartResult{}, ErrConversationNotFound
			}
			if err := tx.Commit(); err != nil {
				return StartResult{}, err
			}
			return StartResult{Turn: existing, Conversation: conv, Replayed: false}, nil
		default:
			return StartResult{}, fmt.Errorf("unknown turn status %q", existing.Status)
		}
	}

	// No turn row: create/find the conversation.
	var conv Conversation
	var conversationID int64
	if explicitConversationID != nil {
		c, ok, err := getConversation(tx, *explicitConversationID)
		if err != nil {
			return StartResult{}, err
		}
		if !ok {
			return StartResult{}, ErrConversationNotFound
		}
		conv = c
		conversationID = c.ID
		busy, err := hasRunningTurn(tx, conversationID, clientTurnID)
		if err != nil {
			return StartResult{}, err
		}
		if busy {
			return StartResult{}, ErrConversationBusy
		}
	} else {
		now := nowISO()
		res, err := tx.Exec(
			`INSERT INTO conversations(created_at, updated_at, title, draft_id) VALUES(?, ?, NULL, NULL)`,
			now, now,
		)
		if err != nil {
			return StartResult{}, err
		}
		conversationID, err = res.LastInsertId()
		if err != nil {
			return StartResult{}, err
		}
	}
	now := nowISO()
	userRes, err := tx.Exec(
		`INSERT INTO messages(conversation_id, role, content, payload_json) VALUES(?, 'user', ?, NULL)`,
		conversationID, question,
	)
	if err != nil {
		return StartResult{}, err
	}
	userMessageID, err := userRes.LastInsertId()
	if err != nil {
		return StartResult{}, err
	}
	if _, err := tx.Exec(
		`UPDATE conversations SET updated_at=?,
		 title = CASE WHEN title IS NULL OR title = '' THEN ? ELSE title END
		 WHERE id=?`,
		now, titleFrom(question), conversationID,
	); err != nil {
		return StartResult{}, err
	}
	if _, err := tx.Exec(
		`INSERT INTO chat_turns(client_turn_id, conversation_id, user_message_id, assistant_message_id,
		 request_hash, status, attempts, error_code, created_at, updated_at)
		 VALUES(?, ?, ?, NULL, ?, 'running', 1, NULL, ?, ?)`,
		clientTurnID, conversationID, userMessageID, requestHash, now, now,
	); err != nil {
		return StartResult{}, mapTurnDBError(err)
	}
	c, ok, err := getConversation(tx, conversationID)
	if err != nil {
		return StartResult{}, err
	}
	if !ok {
		return StartResult{}, ErrConversationNotFound
	}
	conv = c
	if err := tx.Commit(); err != nil {
		return StartResult{}, err
	}
	turn := Turn{
		ClientTurnID:   clientTurnID,
		ConversationID: conversationID,
		UserMessageID:  userMessageID,
		RequestHash:    requestHash,
		Status:         "running",
		Attempts:       1,
		CreatedAt:      now,
		UpdatedAt:      now,
	}
	return StartResult{Turn: turn, Conversation: conv, Replayed: false}, nil
}

func mapTurnDBError(err error) error {
	if err == nil {
		return nil
	}
	msg := err.Error()
	if strings.Contains(msg, "UNIQUE constraint failed") && strings.Contains(msg, "chat_turns") {
		if strings.Contains(msg, "conversation_id") {
			return ErrConversationBusy
		}
		return ErrTurnInProgress
	}
	return err
}

func getMessageByID(q queryer, id int64) (*Message, error) {
	var m Message
	var payload sql.NullString
	err := q.QueryRow(
		`SELECT id, role, content, payload_json FROM messages WHERE id=?`, id,
	).Scan(&m.ID, &m.Role, &m.Content, &payload)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if payload.Valid && strings.TrimSpace(payload.String) != "" && payload.String != "null" {
		if err := json.Unmarshal([]byte(payload.String), &m.Extras); err != nil {
			return nil, fmt.Errorf("corrupt payload_json in message %d: %w", m.ID, err)
		}
	}
	return &m, nil
}

// CompleteTurn inserts the assistant message, links it on the turn and marks
// the turn completed in one transaction. Returns the persisted message and
// updated conversation.
func (s *Store) CompleteTurn(clientTurnID string, assistant Message) (Message, Conversation, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	tx, err := s.db.Begin()
	if err != nil {
		return Message{}, Conversation{}, err
	}
	defer tx.Rollback()
	turn, err := scanTurn(tx.QueryRow(
		`SELECT `+turnColumns+` FROM chat_turns WHERE client_turn_id=?`, clientTurnID,
	))
	if errors.Is(err, sql.ErrNoRows) {
		return Message{}, Conversation{}, ErrTurnNotFound
	}
	if err != nil {
		return Message{}, Conversation{}, err
	}
	if turn.Status != "running" {
		return Message{}, Conversation{}, ErrTurnNotRunning
	}
	var payload any
	if len(assistant.Extras) > 0 {
		data, err := json.Marshal(assistant.Extras)
		if err != nil {
			return Message{}, Conversation{}, err
		}
		payload = string(data)
	}
	res, err := tx.Exec(
		`INSERT INTO messages(conversation_id, role, content, payload_json) VALUES(?, 'assistant', ?, ?)`,
		turn.ConversationID, assistant.Content, payload,
	)
	if err != nil {
		return Message{}, Conversation{}, err
	}
	assistantID, err := res.LastInsertId()
	if err != nil {
		return Message{}, Conversation{}, err
	}
	now := nowISO()
	upd, err := tx.Exec(
		`UPDATE chat_turns SET assistant_message_id=?, status='completed', error_code=NULL, updated_at=?
		 WHERE client_turn_id=? AND status='running'`,
		assistantID, now, clientTurnID,
	)
	if err != nil {
		return Message{}, Conversation{}, err
	}
	if n, _ := upd.RowsAffected(); n != 1 {
		return Message{}, Conversation{}, ErrTurnNotRunning
	}
	if _, err := tx.Exec(`UPDATE conversations SET updated_at=? WHERE id=?`, now, turn.ConversationID); err != nil {
		return Message{}, Conversation{}, err
	}
	if err := tx.Commit(); err != nil {
		return Message{}, Conversation{}, err
	}
	assistant.ID = assistantID
	assistant.Role = "assistant"
	conv, ok, err := s.GetConversation(turn.ConversationID)
	if err != nil {
		return Message{}, Conversation{}, err
	}
	if !ok {
		return Message{}, Conversation{}, ErrConversationNotFound
	}
	return assistant, conv, nil
}

// FailTurn marks a running turn failed or cancelled. No partial assistant
// message is stored.
func (s *Store) FailTurn(clientTurnID, status, errorCode string) error {
	if status != "failed" && status != "cancelled" {
		return fmt.Errorf("invalid terminal turn status %q", status)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	_, err := s.db.Exec(
		`UPDATE chat_turns SET status=?, error_code=?, updated_at=? WHERE client_turn_id=? AND status='running'`,
		status, errorCode, nowISO(), clientTurnID,
	)
	return err
}
