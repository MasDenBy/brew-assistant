package chats

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func tempDB(t *testing.T) string {
	t.Helper()
	return filepath.Join(t.TempDir(), "nested", "chats.db")
}

func TestConversationCRUDAndTitle(t *testing.T) {
	path := tempDB(t)
	st, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()

	res, err := st.StartTurn("turn-1", "hash-1", "Tell me about Cascade hops.", nil)
	if err != nil {
		t.Fatal(err)
	}
	if res.Replayed || res.Turn.Status != "running" || res.Turn.Attempts != 1 {
		t.Fatalf("unexpected start result: %+v", res)
	}
	if res.Conversation.Title != "Tell me about Cascade hops." {
		t.Fatalf("title = %q", res.Conversation.Title)
	}
	if res.Turn.AssistantTurnID() != "turn-1#1" {
		t.Fatalf("assistant_turn_id = %q", res.Turn.AssistantTurnID())
	}
	msg, conv, err := st.CompleteTurn("turn-1", Message{
		Role:    "assistant",
		Content: "Use Centennial [1].",
		Extras: map[string]any{
			"sources": []any{}, "scope": []string{"hop"}, "model": "m", "temperature": 0.3,
			"refused": false, "personal_records": []any{}, "personal_caption": nil,
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if msg.ID == 0 || conv.ID != res.Conversation.ID {
		t.Fatalf("bad complete result: %+v %+v", msg, conv)
	}

	list := st.ListConversations(50)
	if len(list) != 1 || list[0].ID != res.Conversation.ID {
		t.Fatalf("list conversations: %+v", list)
	}
	messages, err := st.GetMessages(res.Conversation.ID)
	if err != nil {
		t.Fatal(err)
	}
	if len(messages) != 2 {
		t.Fatalf("messages = %d, want 2", len(messages))
	}
	if messages[0].Role != "user" || messages[0].Content != "Tell me about Cascade hops." {
		t.Fatalf("user message wrong: %+v", messages[0])
	}
	if messages[1].Role != "assistant" || messages[1].Extras["model"] != "m" {
		t.Fatalf("assistant message wrong: %+v", messages[1])
	}
	// Second user message must not overwrite the title.
	res2, err := st.StartTurn("turn-2", "hash-2", "A much later different question", &res.Conversation.ID)
	if err != nil {
		t.Fatal(err)
	}
	if res2.Conversation.Title != "Tell me about Cascade hops." {
		t.Fatalf("title overwritten: %q", res2.Conversation.Title)
	}
	if _, _, err := st.CompleteTurn("turn-2", Message{Role: "assistant", Content: "ok"}); err != nil {
		t.Fatal(err)
	}
	// Long first message truncation.
	long := strings.Repeat("x", 200)
	res3, err := st.StartTurn("turn-3", "hash-3", long, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len([]rune(res3.Conversation.Title)) != MaxTitleChars || !strings.HasSuffix(res3.Conversation.Title, "…") {
		t.Fatalf("long title wrong: %q", res3.Conversation.Title)
	}
	if _, _, err := st.CompleteTurn("turn-3", Message{Role: "assistant", Content: "ok"}); err != nil {
		t.Fatal(err)
	}
	list = st.ListConversations(50)
	if list[0].ID != res3.Conversation.ID {
		t.Fatalf("newest conversation not first: %+v", list)
	}
	deleted, err := st.DeleteConversation(res.Conversation.ID)
	if err != nil || !deleted {
		t.Fatalf("delete: %v %v", deleted, err)
	}
	messages, _ = st.GetMessages(res.Conversation.ID)
	if len(messages) != 0 {
		t.Fatalf("cascade messages left: %d", len(messages))
	}
	if _, ok, _ := st.GetTurn("turn-1"); ok {
		t.Fatal("chat_turns row should cascade on conversation delete")
	}
}

func TestTurnIdempotencyStateMachine(t *testing.T) {
	st, err := Open(tempDB(t))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()

	// New turn.
	res, err := st.StartTurn("t1", "hash", "Question one", nil)
	if err != nil {
		t.Fatal(err)
	}
	convID := res.Conversation.ID
	// Running, same id -> 409 turn_in_progress.
	if _, err := st.StartTurn("t1", "hash", "Question one", nil); !errors.Is(err, ErrTurnInProgress) {
		t.Fatalf("expected ErrTurnInProgress, got %v", err)
	}
	// Different turn id while running -> conversation_busy.
	if _, err := st.StartTurn("t2", "hash2", "Other", &convID); !errors.Is(err, ErrConversationBusy) {
		t.Fatalf("expected ErrConversationBusy, got %v", err)
	}
	// Complete.
	done, _, err := st.CompleteTurn("t1", Message{Role: "assistant", Content: "Answer one"})
	if err != nil {
		t.Fatal(err)
	}
	// Replay completed: same assistant message, no new rows, no new title.
	replay, err := st.StartTurn("t1", "hash", "Question one", &convID)
	if err != nil {
		t.Fatal(err)
	}
	if !replay.Replayed || replay.AssistantMessage == nil || replay.AssistantMessage.ID != done.ID || replay.AssistantMessage.Content != "Answer one" {
		t.Fatalf("bad replay: %+v", replay)
	}
	msgs, _ := st.GetMessages(convID)
	if len(msgs) != 2 {
		t.Fatalf("replay added rows: %d", len(msgs))
	}
	// Different hash -> idempotency_conflict.
	if _, err := st.StartTurn("t1", "otherhash", "Question one", nil); !errors.Is(err, ErrIdempotencyConflict) {
		t.Fatalf("expected conflict, got %v", err)
	}
	// Different explicit conversation id -> conflict.
	other, err := st.StartTurn("t-other", "h-other", "Another question", nil)
	if err != nil {
		t.Fatal(err)
	}
	otherConv := other.Conversation.ID
	if _, err := st.StartTurn("t1", "hash", "Question one", &otherConv); !errors.Is(err, ErrIdempotencyConflict) {
		t.Fatalf("expected explicit conversation conflict, got %v", err)
	}

	// Failed turn can be reclaimed with same id/hash; attempts increments,
	// same user message reused, only one user message.
	failRes, err := st.StartTurn("t-fail", "hf", "Will fail", &convID)
	if err != nil {
		t.Fatal(err)
	}
	if err := st.FailTurn("t-fail", "failed", "generation_failed"); err != nil {
		t.Fatal(err)
	}
	failReplay, err := st.StartTurn("t-fail", "hf", "Will fail", &convID)
	if err != nil {
		t.Fatal(err)
	}
	if failReplay.Replayed || failReplay.Turn.Attempts != 2 || failReplay.Turn.UserMessageID != failRes.Turn.UserMessageID {
		t.Fatalf("bad reclaim: %+v", failReplay)
	}
	if failReplay.Turn.ErrorCode != nil {
		t.Fatalf("error_code not cleared: %v", *failReplay.Turn.ErrorCode)
	}
	msgs, _ = st.GetMessages(convID)
	userCount := 0
	for _, m := range msgs {
		if m.Role == "user" && m.Content == "Will fail" {
			userCount++
		}
	}
	if userCount != 1 {
		t.Fatalf("reclaim duplicated user message: %d", userCount)
	}
	// Cancelled turn also reclaims.
	if err := st.FailTurn("t-fail", "cancelled", "client_disconnected"); err != nil {
		t.Fatal(err)
	}
	reclaim2, err := st.StartTurn("t-fail", "hf", "Will fail", &convID)
	if err != nil {
		t.Fatal(err)
	}
	if reclaim2.Turn.Attempts != 3 {
		t.Fatalf("attempts = %d, want 3", reclaim2.Turn.Attempts)
	}
	if _, _, err := st.CompleteTurn("t-fail", Message{Role: "assistant", Content: "Finally"}); err != nil {
		t.Fatal(err)
	}
	// Unknown conversation explicit -> not found.
	bad := int64(999999)
	if _, err := st.StartTurn("t-notfound", "h", "Q", &bad); !errors.Is(err, ErrConversationNotFound) {
		t.Fatalf("expected not found, got %v", err)
	}
	if _, _, err := st.CompleteTurn("t1", Message{Role: "assistant", Content: "again"}); !errors.Is(err, ErrTurnNotRunning) {
		t.Fatalf("expected not running, got %v", err)
	}
}

func TestRecoverInterruptedOnStartup(t *testing.T) {
	path := tempDB(t)
	st, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	res, err := st.StartTurn("stale-1", "hash", "Mid-flight", nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := st.Close(); err != nil {
		t.Fatal(err)
	}
	reopened, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer reopened.Close()
	turn, ok, err := reopened.GetTurn("stale-1")
	if err != nil || !ok {
		t.Fatalf("turn missing: %v %v", ok, err)
	}
	if turn.Status != "failed" || turn.ErrorCode == nil || *turn.ErrorCode != "interrupted" {
		t.Fatalf("stale turn not recovered: %+v", turn)
	}
	// A retry with the same id must reclaim it as attempt 2.
	again, err := reopened.StartTurn("stale-1", "hash", "Mid-flight", &res.Conversation.ID)
	if err != nil {
		t.Fatal(err)
	}
	if again.Turn.Attempts != 2 || again.Replayed {
		t.Fatalf("reclaim after interruption: %+v", again)
	}
}

func TestLegacyPythonDatabaseCompatibility(t *testing.T) {
	src, err := os.Open(filepath.Join("testdata", "legacy_chats.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	dstPath := tempDB(t)
	if err := os.MkdirAll(filepath.Dir(dstPath), 0o755); err != nil {
		t.Fatal(err)
	}
	dst, err := os.Create(dstPath)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := io.Copy(dst, src); err != nil {
		t.Fatal(err)
	}
	dst.Close()

	st, err := Open(dstPath)
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	list := st.ListConversations(50)
	if len(list) != 2 {
		t.Fatalf("legacy conversations = %d: %+v", len(list), list)
	}
	var withMessages Conversation
	for _, c := range list {
		if c.DraftID != nil && *c.DraftID == 42 {
			withMessages = c
		}
	}
	if withMessages.ID == 0 {
		t.Fatalf("draft binding lost: %+v", list)
	}
	msgs, err := st.GetMessages(withMessages.ID)
	if err != nil {
		t.Fatal(err)
	}
	if len(msgs) != 2 {
		t.Fatalf("legacy messages = %d", len(msgs))
	}
	if msgs[0].Role != "user" || msgs[0].Content != "Can I substitute Cascade hops?" {
		t.Fatalf("legacy user message: %+v", msgs[0])
	}
	if msgs[1].Role != "assistant" || msgs[1].Extras["model"] != "qwen2.5:7b" {
		t.Fatalf("legacy assistant extras: %+v", msgs[1].Extras)
	}
	if msgs[1].Extras["refused"] != false {
		t.Fatalf("legacy refused flag: %#v", msgs[1].Extras["refused"])
	}
	sources, ok := msgs[1].Extras["sources"].([]any)
	if !ok || len(sources) != 1 {
		t.Fatalf("legacy sources: %#v", msgs[1].Extras["sources"])
	}
	// Python's schema_version key must remain untouched.
	var pyVersion string
	if err := st.db.QueryRow(`SELECT value FROM meta WHERE key='schema_version'`).Scan(&pyVersion); err != nil || pyVersion != "1" {
		t.Fatalf("python schema_version changed: %q %v", pyVersion, err)
	}
	var userVersion int
	if err := st.db.QueryRow(`PRAGMA user_version`).Scan(&userVersion); err != nil || userVersion != 1 {
		t.Fatalf("go user_version = %d err=%v", userVersion, err)
	}
	// New turns can be added to the legacy conversation without touching old rows.
	res, err := st.StartTurn("new-on-legacy", "h", "Follow-up", &withMessages.ID)
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := st.CompleteTurn("new-on-legacy", Message{Role: "assistant", Content: "Answer"}); err != nil {
		t.Fatal(err)
	}
	msgs, _ = st.GetMessages(withMessages.ID)
	if len(msgs) != 4 || msgs[len(msgs)-1].Content != "Answer" {
		t.Fatalf("messages after new legacy turn = %d", len(msgs))
	}
	_ = res
}
