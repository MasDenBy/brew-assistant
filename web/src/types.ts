export interface ModelInfo {
  name: string;
  installed: boolean;
  is_default: boolean;
  temperature: number;
  num_ctx: number;
  reasoning: boolean;
}

export interface ScopeInfo {
  type: string;
  label: string;
  count: number;
}

export interface KnowledgeStatus {
  ready: boolean;
  reason?: string;
  build_id?: number;
  embedding_model: string;
  dimensions: number;
  generation_id: string;
  chunk_count: number;
  type_counts: Record<string, number>;
  created_at?: string;
}

export interface Bootstrap {
  default_model: string;
  models: ModelInfo[];
  ollama_reachable: boolean;
  temperature: number;
  top_k: number;
  num_ctx: number;
  max_history_turns: number;
  scopes: ScopeInfo[];
  knowledge: KnowledgeStatus;
  features: Record<string, boolean>;
}

export interface Source {
  source: string;
  type: string;
  title: string;
  guideline: string | null;
  content: string;
}

export interface ChatMessage {
  id?: number;
  role: "user" | "assistant";
  content: string;
  sources?: Source[];
  scope?: string[];
  model?: string;
  temperature?: number;
  refused?: boolean;
  personal_records?: unknown[];
  personal_caption?: string | null;
  applied_changes?: unknown[];
}

export interface Conversation {
  id: number;
  title: string;
  updated_at: string;
  draft_id: number | null;
}

export interface IngestJob {
  job_id: string;
  status: "running" | "completed" | "failed";
  stage: string;
  progress_done: number;
  progress_total: number;
  started_at: string;
  finished_at?: string;
  stats?: {
    documents: number;
    chunks: number;
    chunks_by_type: Record<string, number>;
    capped: number;
    longest: number;
    warnings?: string[];
    build: {
      build_id: number;
      embedding_model: string;
      dimensions: number;
      generation_id: string;
      created_at: string;
      chunk_count: number;
    };
  };
  error?: string;
}

export interface StartEvent {
  conversation_id: number;
  user_message_id: number;
  assistant_turn_id: string;
  replayed?: boolean;
}

export interface SourcesEvent {
  revision: number;
  sources: Source[];
}

export interface ToolEvent {
  step: number;
  call_id: string;
  name: string;
  label: string;
  phase: "started" | "finished";
  ok?: boolean;
  duration_ms?: number;
}

export interface ChangeEvent {
  step: number;
  call_id: string;
  text: string;
}

export interface NoticeEvent {
  level: "info" | "warning" | "error";
  code: string;
  text: string;
}

export interface DeltaEvent {
  text: string;
}

export interface DoneEvent {
  conversation: Conversation;
  message: ChatMessage;
  draft_id?: number | null;
  session?: { tools_degraded?: boolean };
}

export interface ChatErrorEvent {
  code: string;
  message: string;
  retryable: boolean;
}

export interface ChatRequest {
  client_turn_id: string;
  conversation_id?: number | null;
  question: string;
  model?: string;
  temperature?: number;
  top_k?: number;
  scope?: string[];
}
