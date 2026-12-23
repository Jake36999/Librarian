// The only way the interface reaches the core: JSON over loopback with the
// page token, and one event stream. Nothing here holds a key.

export interface Options {
  base: string;            // "" in the website (same origin), "http://127.0.0.1:port" in Obsidian
  token: string;
  host: "website" | "obsidian";
  openNote?: (name: string, path: string) => void;   // Obsidian opens the real note
  openElsewhere?: () => void;                        // "Open in browser" / "Open in Obsidian"
  manageKeys?: () => void;                           // Obsidian: keys live in its secret storage
}

export class ApiError extends Error {
  constructor(public status: number, public body: Record<string, unknown>) {
    super(String(body.error ?? `HTTP ${status}`));
  }
}

export type Event = { seq: number; type: string; epoch?: string; [key: string]: unknown };
export type EventCursor = { epoch?: string; last_seq?: number };

export class Api {
  constructor(private opts: Options) {}

  private async request(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<any> {
    const response = await fetch(this.opts.base + path, {
      method, signal,
      headers: { "Content-Type": "application/json", "X-Librarian-Token": this.opts.token },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({ error: `HTTP ${response.status}` }));
    if (!response.ok) throw new ApiError(response.status, data);
    return data;
  }

  get(path: string, signal?: AbortSignal): Promise<any> { return this.request("GET", path, undefined, signal); }
  post(path: string, body: unknown = {}): Promise<any> { return this.request("POST", path, body); }

  async downloadOriginal(source: string, filename: string): Promise<void> {
    const response = await fetch(`${this.opts.base}/api/source-original?source=${encodeURIComponent(source)}`,
      {headers:{'X-Librarian-Token':this.opts.token}});
    if (!response.ok) throw new ApiError(response.status, await response.json().catch(()=>({})));
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement('a');
    link.href = url; link.download = filename; link.click();
    setTimeout(()=>URL.revokeObjectURL(url), 1000);
  }

  /** The composer's paperclip: raw bytes, not JSON - too large and the wrong shape. */
  async attach(file: File, dir = "Inbox"): Promise<{ path: string; name: string }> {
    const qs = `dir=${encodeURIComponent(dir)}&name=${encodeURIComponent(file.name)}`;
    const response = await fetch(`${this.opts.base}/api/attach?${qs}`, {
      method: "POST", headers: { "X-Librarian-Token": this.opts.token }, body: file,
    });
    const data = await response.json().catch(() => ({ error: `HTTP ${response.status}` }));
    if (!response.ok) throw new ApiError(response.status, data);
    return data;
  }

  /** A person's own tool call, at their tier, through the core's registry. */
  tool(name: string, args: Record<string, unknown> = {}, session = ""): Promise<any> {
    return this.post(`/api/tool/${encodeURIComponent(name)}`, { arguments: args, session });
  }

  /** The event stream. Reconnects from an epoch-bound sequence cursor. */
  events(cursor: EventCursor | undefined, onEvent: (e: Event) => void,
         onStatus: (live: boolean) => void): () => void {
    let last = Number.isInteger(cursor?.last_seq) && (cursor?.last_seq ?? -1) >= 0
      ? Number(cursor?.last_seq) : 0;
    let epoch = typeof cursor?.epoch === "string" ? cursor.epoch : "";
    let source: EventSource | null = null;
    let closed = false;
    let reconnect = 0;
    const open = () => {
      const url = `${this.opts.base}/api/events?token=${encodeURIComponent(this.opts.token)}` +
        `&since=${last}&epoch=${encodeURIComponent(epoch)}`;
      source = new EventSource(url);
      source.onopen = () => onStatus(true);
      source.onmessage = () => undefined;
      source.onerror = () => {
        onStatus(false);
        source?.close();
        if (!closed) reconnect = window.setTimeout(open, 1500);
      };
      const handle = (message: MessageEvent) => {
        // Native DOM EventSource error events share the "error" event name but carry
        // no JSON payload (`message.data === undefined`); ignore them here so they
        // never throw on Core disconnect/shutdown.
        if (typeof message.data !== "string" || !message.data) return;
        let event: Event;
        try { event = JSON.parse(message.data) as Event; } catch { return; }
        // A Core restart can reuse low sequence numbers. Its resync marker
        // must be handled before the normal de-duplication check, otherwise a
        // browser silently discards the instruction to refresh canonical state.
        if (event.type === "resync_required") {
          if (typeof event.epoch === "string") epoch = event.epoch;
          if (Number.isInteger(event.seq) && event.seq >= 0) last = event.seq;
          onEvent(event);
          return;
        }
        if (event.seq <= last) return;
        if (typeof event.epoch === "string" && event.epoch) epoch = event.epoch;
        last = event.seq;
        onEvent(event);
      };
      for (const type of EVENT_TYPES) source.addEventListener(type, handle as EventListener);
    };
    open();
    return () => { closed = true; window.clearTimeout(reconnect); source?.close(); };
  }
}

export const EVENT_TYPES = [
  "user", "text", "tool_call", "tool_result", "turn_done", "error", "stopped",
  "permission_request", "permission_decided", "mode_changed", "tiers_changed",
  "session_attached", "conversation_reset", "person_acted",
  "question_asked", "question_answered",
  "action_started", "action_progress", "action_done", "action_dismissed", "library_switched", "reply_reviewed",
  "checkpoint_created", "checkpoint_resolved",
  "route_health_changed", "workflow_preflight", "resync_required",
  "work_changed", "work_result", "work_integrity", "work_reconciled",
];
