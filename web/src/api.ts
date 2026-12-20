import type {
  Bootstrap,
  ChangeEvent,
  ChatErrorEvent,
  ChatRequest,
  Conversation,
  DeltaEvent,
  DoneEvent,
  IngestJob,
  NoticeEvent,
  SourcesEvent,
  StartEvent,
  ToolEvent,
} from "./types";

export class ApiError extends Error {
  status: number;
  code: string;
  retryable: boolean;

  constructor(message: string, status = 0, code = "request_failed", retryable = false) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryable = retryable;
  }
}

async function errorFromResponse(resp: Response): Promise<ApiError> {
  let code = "request_failed";
  let message = `Request failed (HTTP ${resp.status})`;
  try {
    const body = (await resp.json()) as { code?: string; message?: string };
    if (body.code) code = body.code;
    if (body.message) message = body.message;
  } catch {
    // ignore non-JSON error body
  }
  const retryable = resp.status === 409 || resp.status >= 500;
  return new ApiError(message, resp.status, code, retryable);
}

async function requestJSON<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, init);
  if (!resp.ok) {
    throw await errorFromResponse(resp);
  }
  if (resp.status === 204) {
    return undefined as T;
  }
  return (await resp.json()) as T;
}

export function getBootstrap(): Promise<Bootstrap> {
  return requestJSON<Bootstrap>("/api/bootstrap");
}

export async function listConversations(): Promise<Conversation[]> {
  const data = await requestJSON<{ conversations: Conversation[] }>("/api/chats");
  return data.conversations ?? [];
}

export function getConversation(
  id: number,
): Promise<{ conversation: Conversation; messages: import("./types").ChatMessage[] }> {
  return requestJSON(`/api/chats/${id}`);
}

export async function deleteConversation(id: number): Promise<void> {
  await requestJSON<void>(`/api/chats/${id}`, { method: "DELETE" });
}

export async function startIngest(): Promise<IngestJob> {
  const resp = await fetch("/api/ingest", { method: "POST" });
  if (resp.status === 202) {
    return (await resp.json()) as IngestJob;
  }
  if (resp.status === 409) {
    const body = (await resp.json()) as { job?: IngestJob };
    if (body.job) return body.job;
  }
  throw await errorFromResponse(resp);
}

export function getIngestJob(jobId: string): Promise<IngestJob> {
  return requestJSON<IngestJob>(`/api/ingest/${encodeURIComponent(jobId)}`);
}

export interface ChatHandlers {
  onStart?: (data: StartEvent) => void;
  onSources?: (data: SourcesEvent) => void;
  onTool?: (data: ToolEvent) => void;
  onChange?: (data: ChangeEvent) => void;
  onNotice?: (data: NoticeEvent) => void;
  onDelta?: (data: DeltaEvent) => void;
  onDone?: (data: DoneEvent) => void;
  onError?: (data: ChatErrorEvent) => void;
}

function parseSSEFrame(frame: string): { event: string; data: unknown } | null {
  let event = "message";
  const dataLines: string[] = [];
  for (const rawLine of frame.split("\n")) {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line.startsWith("event:")) {
      event = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (dataLines.length === 0) return null;
  try {
    return { event, data: JSON.parse(dataLines.join("\n")) };
  } catch {
    return null;
  }
}

function dispatchEvent(event: string, data: unknown, handlers: ChatHandlers): void {
  // Unknown event types are ignored for forward compatibility.
  switch (event) {
    case "start":
      handlers.onStart?.(data as StartEvent);
      break;
    case "sources":
      handlers.onSources?.(data as SourcesEvent);
      break;
    case "tool":
      handlers.onTool?.(data as ToolEvent);
      break;
    case "change":
      handlers.onChange?.(data as ChangeEvent);
      break;
    case "notice":
      handlers.onNotice?.(data as NoticeEvent);
      break;
    case "delta":
      handlers.onDelta?.(data as DeltaEvent);
      break;
    case "done":
      handlers.onDone?.(data as DoneEvent);
      break;
    case "error":
      handlers.onError?.(data as ChatErrorEvent);
      break;
    default:
      break;
  }
}

export async function streamChat(
  req: ChatRequest,
  handlers: ChatHandlers,
  signal?: AbortSignal,
): Promise<void> {
  let resp: Response;
  try {
    resp = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(req),
      signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(
      err instanceof Error ? err.message : "Network error",
      0,
      "network_error",
      true,
    );
  }
  if (!resp.ok) {
    throw await errorFromResponse(resp);
  }
  if (!resp.body) {
    throw new ApiError("Streaming response is not supported", 0, "streaming_unsupported", false);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const processFrame = (frame: string) => {
    const parsed = parseSSEFrame(frame);
    if (parsed) dispatchEvent(parsed.event, parsed.data, handlers);
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      if (buffer.includes("\r\n")) {
        buffer = buffer.replace(/\r\n/g, "\n");
      }
      let sep = buffer.indexOf("\n\n");
      while (sep >= 0) {
        const frame = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        if (frame.trim() !== "") processFrame(frame);
        sep = buffer.indexOf("\n\n");
      }
    }
    buffer += decoder.decode();
    if (buffer.includes("\r\n")) {
      buffer = buffer.replace(/\r\n/g, "\n");
    }
    if (buffer.trim() !== "") {
      processFrame(buffer);
    }
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // ignore
    }
  }
}
