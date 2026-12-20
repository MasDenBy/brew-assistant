import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";
import {
  ApiError,
  deleteConversation,
  getBootstrap,
  getConversation,
  getIngestJob,
  listConversations,
  startIngest,
  streamChat,
} from "./api";
import { Markdown } from "./Markdown";
import { SourcesPanel } from "./SourcesPanel";
import { formatTemperature, newTurnID, savedAge } from "./format";
import type {
  Bootstrap,
  ChatMessage,
  ChatRequest,
  Conversation,
  IngestJob,
  NoticeEvent,
  Source,
  ToolEvent,
} from "./types";

interface PendingError {
  code: string;
  message: string;
  retryable: boolean;
}

interface PendingTurn {
  clientTurnId: string;
  request: ChatRequest;
  userContent: string;
  assistantContent: string;
  sourcesRevision: number;
  sources: Source[];
  notices: NoticeEvent[];
  tools: ToolEvent[];
  appliedChanges: string[];
  startUserId?: number;
  assistantTurnId?: string;
  error?: PendingError;
  status: "streaming" | "error";
}

const EXAMPLES = [
  "Can I substitute Cascade hops?",
  "What is a typical gravity range for a Czech Pilsner?",
  "Which yeast should I use for a Hefeweizen?",
];

function syncURL(id: number | null) {
  try {
    const url = new URL(window.location.href);
    if (id === null) {
      url.searchParams.delete("chat");
    } else {
      url.searchParams.set("chat", String(id));
    }
    window.history.replaceState(null, "", url.pathname + url.search + url.hash);
  } catch {
    // URL persistence is best-effort.
  }
}

function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return String(err);
}

function sortConversations(list: Conversation[]): Conversation[] {
  return [...list].sort((a, b) => {
    const cmp = (b.updated_at || "").localeCompare(a.updated_at || "");
    return cmp !== 0 ? cmp : b.id - a.id;
  });
}

function appliedChangeTexts(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const item of value) {
    if (typeof item === "string") out.push(item);
    else if (item && typeof item === "object" && "text" in item) {
      const text = (item as { text?: unknown }).text;
      if (typeof text === "string") out.push(text);
    }
  }
  return out;
}

function ActivityRows({ tools, notices, changes }: {
  tools: ToolEvent[];
  notices: NoticeEvent[];
  changes: string[];
}) {
  if (tools.length === 0 && notices.length === 0 && changes.length === 0) return null;
  return (
    <div className="activity-list">
      {tools.map((tool) => (
        <div className="activity-row" key={tool.call_id}>
          {tool.phase === "started" ? (
            <span className="spinner" aria-hidden="true" />
          ) : tool.ok === false ? (
            <span className="activity-icon error" aria-hidden="true">✕</span>
          ) : (
            <span className="activity-icon ok" aria-hidden="true">✓</span>
          )}
          <span>{tool.label}</span>
          {typeof tool.duration_ms === "number" && (
            <span className="activity-duration">{Math.round(tool.duration_ms)} ms</span>
          )}
        </div>
      ))}
      {notices.map((notice, index) => (
        <div className={`notice-row ${notice.level}`} key={`${notice.code}-${index}`} title={notice.code}>
          <span className="notice-icon" aria-hidden="true">
            {notice.level === "error" ? "✕" : notice.level === "warning" ? "!" : "i"}
          </span>
          <span>{notice.text}</span>
        </div>
      ))}
      {changes.map((change, index) => (
        <div className="change-row" key={`change-${index}`}>
          <span aria-hidden="true">✎</span>
          <span>{change}</span>
        </div>
      ))}
    </div>
  );
}

function MessageBubble({ message }: { message: ChatMessage }) {
  if (message.role === "user") {
    return (
      <div className="msg-row user">
        <div className="bubble user-bubble">{message.content}</div>
      </div>
    );
  }
  const changes = appliedChangeTexts(message.applied_changes);
  const showSources = !message.refused && message.sources && message.sources.length > 0;
  return (
    <div className="msg-row assistant">
      <div className="bubble assistant-bubble">
        <Markdown text={message.content} />
        {changes.length > 0 && (
          <div className="activity-list applied-changes">
            {changes.map((change, index) => (
              <div className="change-row" key={`applied-${index}`}>
                <span aria-hidden="true">✎</span>
                <span>{change}</span>
              </div>
            ))}
          </div>
        )}
        {message.model && (
          <div className="meta">
            model: {message.model}
            {typeof message.temperature === "number"
              ? ` · T=${formatTemperature(message.temperature)}`
              : ""}
          </div>
        )}
        {message.personal_caption && <div className="meta">{message.personal_caption}</div>}
        {showSources && <SourcesPanel sources={message.sources!} scope={message.scope} />}
      </div>
    </div>
  );
}

function PendingBubble({ pending, onRetry }: { pending: PendingTurn; onRetry: () => void }) {
  const streaming = pending.status === "streaming";
  return (
    <div className="msg-row assistant">
      <div className="bubble assistant-bubble pending-bubble">
        {pending.assistantContent ? (
          <Markdown text={pending.assistantContent} />
        ) : streaming ? (
          <div className="thinking">
            <span className="spinner" aria-hidden="true" />
            <span>Thinking…</span>
          </div>
        ) : null}
        <ActivityRows
          tools={pending.tools}
          notices={pending.notices}
          changes={pending.appliedChanges}
        />
        {streaming && pending.sources.length > 0 && (
          <SourcesPanel sources={pending.sources} />
        )}
        {pending.error && (
          <div className="error-box" role="alert">
            <strong>Could not finish this answer</strong>
            <p>{pending.error.message}</p>
            <div className="error-meta">code: {pending.error.code}</div>
            {pending.error.retryable && (
              <button type="button" className="retry-btn" onClick={onRetry}>
                Retry
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

export default function App() {
  const [bootstrap, setBootstrap] = useState<Bootstrap | null>(null);
  const [bootError, setBootError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [conversationId, setConversationId] = useState<number | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [pending, setPending] = useState<PendingTurn | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null);
  const [loadingConversation, setLoadingConversation] = useState(false);
  const [banner, setBanner] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const [ingestJob, setIngestJob] = useState<IngestJob | null>(null);
  const [ingestError, setIngestError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const endRef = useRef<HTMLDivElement | null>(null);

  const refreshConversations = useCallback(async () => {
    try {
      setConversations(sortConversations(await listConversations()));
    } catch {
      // Sidebar refresh is best-effort; the active chat stays usable.
    }
  }, []);

  const refreshBootstrap = useCallback(async () => {
    try {
      setBootstrap(await getBootstrap());
    } catch {
      // keep the previous bootstrap snapshot
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    async function init() {
      try {
        const [boot, convs] = await Promise.all([getBootstrap(), listConversations()]);
        if (cancelled) return;
        setBootstrap(boot);
        setConversations(sortConversations(convs));
        const param = new URLSearchParams(window.location.search).get("chat");
        if (param && /^\d+$/.test(param)) {
          const id = Number(param);
          try {
            const data = await getConversation(id);
            if (cancelled) return;
            setMessages(data.messages);
            setConversationId(id);
          } catch {
            if (!cancelled) syncURL(null);
          }
        }
      } catch (err) {
        if (!cancelled) setBootError(errorMessage(err));
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    void init();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    endRef.current?.scrollIntoView({ block: "end" });
  }, [messages, pending?.assistantContent, pending?.status, pending?.error]);

  // Poll the running ingest job until it reaches a terminal state.
  useEffect(() => {
    if (!ingestJob || ingestJob.status !== "running") return;
    let stopped = false;
    let timer: number | undefined;
    const jobId = ingestJob.job_id;
    const tick = async () => {
      try {
        const next = await getIngestJob(jobId);
        if (stopped) return;
        setIngestJob(next);
        if (next.status === "completed") {
          void refreshBootstrap();
          void refreshConversations();
        } else if (next.status === "running") {
          timer = window.setTimeout(tick, 500);
        }
      } catch (err) {
        if (!stopped) setIngestError(errorMessage(err));
      }
    };
    timer = window.setTimeout(tick, 400);
    return () => {
      stopped = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [ingestJob?.job_id, ingestJob?.status, refreshBootstrap, refreshConversations]);

  async function runTurn(request: ChatRequest, userContent: string) {
    const clientTurnId = request.client_turn_id;
    let startUserId: number | undefined;
    const controller = new AbortController();
    abortRef.current = controller;
    setPending({
      clientTurnId,
      request,
      userContent,
      assistantContent: "",
      sourcesRevision: 0,
      sources: [],
      notices: [],
      tools: [],
      appliedChanges: [],
      status: "streaming",
    });

    const update = (fn: (current: PendingTurn) => PendingTurn) => {
      setPending((prev) => (prev && prev.clientTurnId === clientTurnId ? fn(prev) : prev));
    };

    try {
      await streamChat(
        request,
        {
          onStart: (data) => {
            startUserId = data.user_message_id;
            update((prev) => ({
              ...prev,
              startUserId: data.user_message_id,
              assistantTurnId: data.assistant_turn_id,
            }));
            setConversationId(data.conversation_id);
            syncURL(data.conversation_id);
            void refreshConversations();
          },
          onSources: (data) => {
            update((prev) =>
              data.revision >= prev.sourcesRevision
                ? { ...prev, sources: data.sources, sourcesRevision: data.revision }
                : prev,
            );
          },
          onTool: (data) => {
            update((prev) => {
              const tools = [...prev.tools];
              const idx = tools.findIndex((tool) => tool.call_id === data.call_id);
              if (idx >= 0) tools[idx] = { ...tools[idx], ...data };
              else tools.push(data);
              return { ...prev, tools };
            });
          },
          onChange: (data) => {
            update((prev) => ({ ...prev, appliedChanges: [...prev.appliedChanges, data.text] }));
          },
          onNotice: (data) => {
            update((prev) => {
              if (prev.notices.some((n) => n.code === data.code && n.text === data.text)) return prev;
              return { ...prev, notices: [...prev.notices, data] };
            });
          },
          onDelta: (data) => {
            update((prev) => ({ ...prev, assistantContent: prev.assistantContent + data.text }));
          },
          onDone: (data) => {
            const userMessage: ChatMessage = {
              id: startUserId,
              role: "user",
              content: userContent,
            };
            setPending(null);
            setMessages((prev) => [...prev, userMessage, data.message]);
            setConversationId(data.conversation.id);
            syncURL(data.conversation.id);
            setConversations((prev) => {
              const next = prev.filter((c) => c.id !== data.conversation.id);
              next.unshift(data.conversation);
              return sortConversations(next);
            });
          },
          onError: (data) => {
            update((prev) => ({
              ...prev,
              assistantContent: "",
              status: "error",
              error: { code: data.code, message: data.message, retryable: data.retryable },
            }));
          },
        },
        controller.signal,
      );
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        update((prev) => ({
          ...prev,
          assistantContent: "",
          status: "error",
          error: { code: "cancelled", message: "Generation stopped.", retryable: true },
        }));
      } else if (err instanceof ApiError) {
        update((prev) => ({
          ...prev,
          assistantContent: "",
          status: "error",
          error: { code: err.code, message: err.message, retryable: err.retryable },
        }));
      } else {
        update((prev) => ({
          ...prev,
          assistantContent: "",
          status: "error",
          error: {
            code: "network_error",
            message: errorMessage(err),
            retryable: true,
          },
        }));
      }
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
    }
  }

  function sendQuestion(raw: string) {
    const question = raw.trim();
    if (!question || pending?.status === "streaming") return;
    if (pending && pending.status === "error") {
      // Keep a failed turn's persisted user message visible when the brewer
      // moves on to a different question.
      if (pending.startUserId !== undefined) {
        const failedUser: ChatMessage = {
          id: pending.startUserId,
          role: "user",
          content: pending.userContent,
        };
        setMessages((prev) => [...prev, failedUser]);
      }
      setPending(null);
    }
    setBanner(null);
    const request: ChatRequest = {
      client_turn_id: newTurnID(),
      conversation_id: conversationId ?? undefined,
      question,
      model: bootstrap?.default_model,
    };
    void runTurn(request, question);
  }

  function retryPending() {
    if (!pending || pending.status !== "error") return;
    void runTurn(pending.request, pending.userContent);
  }

  function stopStreaming() {
    abortRef.current?.abort();
  }

  function startNewChat() {
    if (pending?.status === "streaming") return;
    setPending(null);
    setMessages([]);
    setConversationId(null);
    setConfirmDeleteId(null);
    setBanner(null);
    syncURL(null);
  }

  async function openConversation(id: number) {
    if (pending?.status === "streaming") return;
    if (id === conversationId && !pending) return;
    setPending(null);
    setConfirmDeleteId(null);
    setBanner(null);
    setLoadingConversation(true);
    try {
      const data = await getConversation(id);
      setMessages(data.messages);
      setConversationId(data.conversation.id);
      syncURL(data.conversation.id);
    } catch (err) {
      if (err instanceof ApiError && err.code === "conversation_not_found") {
        setConversationId(null);
        setMessages([]);
        syncURL(null);
        void refreshConversations();
      } else {
        setBanner(`Could not load chat history: ${errorMessage(err)}`);
      }
    } finally {
      setLoadingConversation(false);
    }
  }

  async function confirmDelete(id: number) {
    if (pending?.status === "streaming") return;
    try {
      await deleteConversation(id);
      setConversations((prev) => prev.filter((c) => c.id !== id));
      setConfirmDeleteId(null);
      if (conversationId === id) {
        setPending(null);
        setMessages([]);
        setConversationId(null);
        syncURL(null);
      }
    } catch (err) {
      setBanner(`Could not delete the chat: ${errorMessage(err)}`);
      setConfirmDeleteId(null);
    }
  }

  async function handleIngest() {
    setIngestError(null);
    try {
      const job = await startIngest();
      setIngestJob(job);
    } catch (err) {
      setIngestError(errorMessage(err));
    }
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (!input.trim() || pending?.status === "streaming") return;
    const question = input;
    setInput("");
    sendQuestion(question);
  }

  function handleComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      if (pending?.status === "streaming") return;
      if (!input.trim()) return;
      const question = input;
      setInput("");
      sendQuestion(question);
    }
  }

  if (loading) {
    return (
      <div className="fullscreen-state">
        <span className="spinner large" aria-hidden="true" />
        <p>Starting Brew Assistant…</p>
      </div>
    );
  }

  if (bootError || !bootstrap) {
    return (
      <div className="fullscreen-state">
        <div className="error-box">
          <strong>Brew Assistant could not start</strong>
          <p>{bootError ?? "No configuration received."}</p>
          <button type="button" className="retry-btn" onClick={() => window.location.reload()}>
            Reload
          </button>
        </div>
      </div>
    );
  }

  const streaming = pending?.status === "streaming";
  const knowledge = bootstrap.knowledge;
  const ingestRunning = ingestJob?.status === "running";

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <h1>
            <span aria-hidden="true">🍺</span> Brew Assistant
          </h1>
          <p>Local RAG over brewing styles &amp; ingredients</p>
        </div>

        <button
          type="button"
          className="new-chat-btn"
          onClick={startNewChat}
          disabled={streaming}
        >
          ＋ New chat
        </button>

        <section className="sidebar-section chats-section">
          <h2>Chats</h2>
          {conversations.length === 0 ? (
            <p className="muted">No saved chats yet.</p>
          ) : (
            <ul className="chat-list">
              {conversations.map((conversation) => {
                const age = savedAge(conversation.updated_at);
                if (confirmDeleteId === conversation.id) {
                  return (
                    <li className="chat-item confirming" key={conversation.id}>
                      <div className="delete-confirm">
                        <span>Delete “{conversation.title}”?</span>
                        <div className="delete-actions">
                          <button
                            type="button"
                            className="danger-btn"
                            onClick={() => void confirmDelete(conversation.id)}
                            disabled={streaming}
                          >
                            Delete
                          </button>
                          <button
                            type="button"
                            className="ghost-btn"
                            onClick={() => setConfirmDeleteId(null)}
                          >
                            Keep
                          </button>
                        </div>
                      </div>
                    </li>
                  );
                }
                return (
                  <li
                    className={`chat-item ${conversation.id === conversationId ? "active" : ""}`}
                    key={conversation.id}
                  >
                    <button
                      type="button"
                      className="chat-open"
                      onClick={() => void openConversation(conversation.id)}
                      disabled={streaming || loadingConversation}
                      title={age ?? ""}
                    >
                      <span className="chat-title">{conversation.title}</span>
                      {age && <span className="chat-age">{age}</span>}
                    </button>
                    <button
                      type="button"
                      className="chat-delete"
                      aria-label={`Delete chat ${conversation.title}`}
                      title="Delete this chat"
                      onClick={() => setConfirmDeleteId(conversation.id)}
                      disabled={streaming}
                    >
                      🗑️
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </section>

        <section className="sidebar-section settings-section">
          <h2>Settings</h2>
          <div className="info-row">
            <span className="info-label">Model</span>
            <code>{bootstrap.default_model}</code>
          </div>
          <div className="info-row">
            <span className="info-label">Embedding</span>
            <code>{knowledge.embedding_model}</code>
          </div>
          <div className="info-row">
            <span className="info-label">Knowledge</span>
            <span className="info-value">
              {knowledge.ready
                ? `${knowledge.chunk_count} chunks · gen ${knowledge.generation_id}`
                : "not ready"}
            </span>
          </div>
          {!knowledge.ready && (
            <div className="warning-box">
              <strong>Knowledge store is not ready.</strong>
              <span>{knowledge.reason ?? "Run ingestion to build it."}</span>
            </div>
          )}
          {!bootstrap.ollama_reachable && (
            <div className="warning-box">
              <strong>Ollama is not reachable.</strong>
              <span>Start Ollama and reload the page.</span>
            </div>
          )}
          <button
            type="button"
            className="secondary-btn"
            onClick={() => void handleIngest()}
            disabled={ingestRunning}
          >
            {ingestRunning ? "Re-ingesting…" : "Re-ingest data"}
          </button>
          {ingestJob && (
            <p className={`ingest-status ${ingestJob.status}`}>
              {ingestJob.status === "running" &&
                `${ingestJob.stage}${ingestJob.progress_total > 0 ? ` ${ingestJob.progress_done}/${ingestJob.progress_total}` : "…"}`}
              {ingestJob.status === "completed" &&
                `Re-ingested ${ingestJob.stats?.chunks ?? 0} chunks`}
              {ingestJob.status === "failed" && `Re-ingest failed: ${ingestJob.error ?? "unknown error"}`}
            </p>
          )}
          {ingestError && <p className="error-text">{ingestError}</p>}
          <p className="sidebar-footnote">
            Local-first · data stays on this machine
          </p>
        </section>
      </aside>

      <main className="chat-main">
        {banner && (
          <div className="banner error" role="alert">
            <span>{banner}</span>
            <button type="button" onClick={() => setBanner(null)} aria-label="Dismiss">
              ×
            </button>
          </div>
        )}
        <div className="messages-scroll">
          {loadingConversation && (
            <div className="loading-row">
              <span className="spinner" aria-hidden="true" /> Loading conversation…
            </div>
          )}
          {!loadingConversation && messages.length === 0 && !pending && (
            <div className="welcome">
              <div className="welcome-icon" aria-hidden="true">
                🍺
              </div>
              <h2>Ask the brew bench</h2>
              <p>
                Questions about beer styles, hops, malts, yeasts, substitutions, and recipes —
                answered with citations from the local library.
              </p>
              <div className="example-prompts">
                {EXAMPLES.map((example) => (
                  <button
                    type="button"
                    className="example-btn"
                    key={example}
                    onClick={() => sendQuestion(example)}
                  >
                    {example}
                  </button>
                ))}
              </div>
            </div>
          )}
          {messages.map((message, index) => (
            <MessageBubble key={message.id ?? `${message.role}-${index}`} message={message} />
          ))}
          {pending && (
            <>
              <div className="msg-row user">
                <div className="bubble user-bubble">{pending.userContent}</div>
              </div>
              <PendingBubble pending={pending} onRetry={retryPending} />
            </>
          )}
          <div ref={endRef} />
        </div>

        <form className="composer" onSubmit={handleSubmit}>
          <textarea
            className="composer-input"
            value={input}
            onChange={(event) => setInput(event.target.value)}
            onKeyDown={handleComposerKeyDown}
            placeholder="Ask about beer styles, hops, malts, yeasts…"
            rows={1}
            aria-label="Ask a brewing question"
          />
          {streaming ? (
            <button type="button" className="stop-btn" onClick={stopStreaming}>
              Stop
            </button>
          ) : (
            <button type="submit" className="send-btn" disabled={!input.trim()}>
              Send
            </button>
          )}
        </form>
      </main>
    </div>
  );
}
