// The toolbar's popovers: Modes (permission mode and queued actions), the Model
// tile (chat models by click order), and Sessions.

import type { Api, ApiError } from "./api";
import { WORKFLOWS, workflowHint } from "./workflows";
import { COMMANDS, preference, remember } from "./commands";
import { clear, h, when } from "./dom";
import { orderModels } from "./model_order";
import { browseButton, cleanPath } from "./attach";

export const MODES = [
  ["plan", "Plan", "Reads and searches. Writes are refused: the librarian proposes instead."],
  ["ask", "Ask permission", "Every write pauses for you, with Allow once, Allow for this session, or Deny."],
  ["auto", "Auto", "Writes within the phase gate and the vault's settings. Sensitive material still waits for you."],
] as const;

// Titles for workflows that have no shortcut label; what each does and leaves behind is in workflows.ts.
const ACTIONS: Record<string, [string, string]> = {
  "deep-read-staged": ["Deep-read staged sources", ""],
  "review-conversation": ["Review this conversation for sources", ""],
  "weekly-review": ["Weekly review of a pursuit", ""],
};

export const PROVIDERS: Record<string, string> = {
  deepinfra: "DeepInfra", openai: "OpenAI", anthropic: "Anthropic", local: "Local server",
};

const SEEDED = new Set(["deepinfra", "openai", "anthropic", "local"]);

/** Display name for a provider or seeded host id (`preset-deepinfra` → `DeepInfra`). */
export function providerLabel(id: unknown): string {
  const s = String(id ?? "");
  const norm = s.startsWith("preset-") && SEEDED.has(s.slice("preset-".length)) ? s.slice("preset-".length) : s;
  return PROVIDERS[norm] ?? s;
}

const ROLES = ["leads the session", "writes notes", "small tasks"];

function profileMeta(m: any): string {
  if (m.profiling === "queued") return "profiling: awaiting your review in Staging";
  const p = m.profile;
  if (!p) return "unprofiled";
  const parts: string[] = p.shared ? ["shared profile"] : [];
  if (p.suggested_tier) parts.push(String(p.suggested_tier).replace(/_/g, " "));
  if (p.task_class) parts.push(`${p.field_authorship?.task_class === 'owner_created' ? 'Owner' : 'Card'} class: ${String(p.task_class).replace(/_/g, ' ')}`);
  const bestFor = (p.best_for ?? []) as string[];
  if (bestFor.length) parts.push(bestFor.map((t: string) => String(t).replace(/_/g, " ")).join(", "));
  if (p.context_length) parts.push(`${Math.round(p.context_length / 1000)}k ctx`);
  if (p.price_input_per_1m || p.price_output_per_1m) {
    parts.push(`$${p.price_input_per_1m ?? 0} / $${p.price_output_per_1m ?? 0} per 1M`);
  }
  // Tri-state (ROUTE-02): unknown is not "no", and only an explicit "no" blocks leading.
  parts.push(p.tool_calling === true ? "tool calling"
    : p.tool_calling === false ? "no tool calling" : "tool calling unknown");
  return parts.filter(Boolean).join(" · ");
}

// Seeded hosts have two names: the picker lists `deepinfra`, while stored and
// migrated routes use the registry id `preset-deepinfra`.  Compare them as one.
function sameHost(a: unknown, b: unknown): boolean {
  const norm = (v: unknown) => {
    const s = String(v ?? "");
    return s.startsWith("preset-") && SEEDED.has(s.slice("preset-".length)) ? s.slice("preset-".length) : s;
  };
  return norm(a) === norm(b);
}

// The adapter line is protocol evidence from the Core, not a reliability verdict.
function adapterMeta(m: any): string {
  const adapter = m.adapter;
  if (!adapter || typeof adapter !== "object") return "";
  const expectation = adapter.expectation && typeof adapter.expectation === "object" ? adapter.expectation : {};
  const capabilities = adapter.capabilities && typeof adapter.capabilities === "object" ? adapter.capabilities : {};
  const parts = [`adapter: ${String(adapter.id ?? "unknown").replace(/_/g, " ")}`];
  if (!expectation.id) parts.push("no model expectation yet");
  else if (capabilities.tool_use === "unknown") parts.push("tool behaviour unverified");
  else if (capabilities.tool_use === "false") parts.push("tool use unsupported");
  else parts.push(`expectation: ${String(expectation.status ?? "reviewed")}`);
  return parts.join(" · ");
}

function adapterNote(m: any): string {
  const adapter = m.adapter;
  if (!adapter || typeof adapter !== "object") return "";
  const capabilities = adapter.capabilities && typeof adapter.capabilities === "object" ? adapter.capabilities : {};
  if (capabilities.tool_use === "false") return "Tool use unsupported";
  if (capabilities.tool_use === "unknown") return "Tool support unverified";
  return "";
}

export class Popover {
  readonly el: HTMLElement;
  private observer: MutationObserver | null = null;
  /** `id` is mount-unique; `kind` is the stable class the stylesheet targets. */
  constructor(id: string, label: string, readonly button: HTMLElement, kind = "") {
    // Do not use the generic class `popover`: Obsidian owns that class too and
    // gives it a horizontal flex layout, which crushes this shared UI's model
    // picker into narrow columns inside an Obsidian view.
    this.el = h("div", { class: `lib-popover ${kind}`, id, hidden: true, role: "dialog", "aria-label": label });
    button.setAttribute("aria-haspopup", "true");
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", id);
    // MF-008: content usually arrives after the popover opens. When it does,
    // clamp header popovers inside the viewport and focus the first usable control.
    if (typeof MutationObserver !== "undefined") {
      this.observer = new MutationObserver(() => {
        if (this.open) {
          this.clampPosition();
          if (!this.el.contains(document.activeElement)) this.focusFirst();
        }
      });
      this.observer.observe(this.el, { childList: true });
    }
  }
  get open(): boolean { return !this.el.hidden; }
  private clampPosition(): void {
    if (!this.open || !this.el.closest("header")) return;
    this.el.style.left = "";
    this.el.style.right = "";
    const container = this.el.closest(".lib-app") ?? document.documentElement;
    const rootRect = container.getBoundingClientRect();
    const popRect = this.el.getBoundingClientRect();
    const anchorRect = this.el.parentElement?.getBoundingClientRect();
    if (!anchorRect || !popRect.width) return;
    const margin = 8;
    if (popRect.left < rootRect.left + margin) {
      const targetLeft = Math.min(rootRect.left + margin, rootRect.right - margin - popRect.width);
      this.el.style.left = `${Math.round(targetLeft - anchorRect.left)}px`;
      this.el.style.right = "auto";
    } else if (popRect.right > rootRect.right - margin) {
      const targetLeft = Math.max(rootRect.left + margin, rootRect.right - margin - popRect.width);
      this.el.style.left = `${Math.round(targetLeft - anchorRect.left)}px`;
      this.el.style.right = "auto";
    }
  }
  private focusFirst(): void {
    (this.el.querySelector("input:not([disabled]), select:not([disabled]), textarea:not([disabled]), "
      + "button:not([disabled])") as HTMLElement | null)?.focus();
  }
  show(on: boolean): void {
    const wasOpen = this.open;
    const focusInside = this.el.contains(document.activeElement);
    this.el.hidden = !on;
    this.button.setAttribute("aria-expanded", String(on));
    if (on) {
      this.clampPosition();
      this.focusFirst();
    }
    // Closing hands focus back to the trigger, but only if it was inside:
    // a click elsewhere keeps the focus it moved to.
    else if (wasOpen && focusInside) this.button.focus();
  }
  dispose(): void {
    this.observer?.disconnect();
    this.observer = null;
  }
}

// -- Modes ---------------------------------------------------------------------

export function renderModes(pop: Popover, api: Api, mode: string, report: (msg: string) => void,
                            radioName = "librarian-mode"): void {
  let confirmed = mode;                       // the last mode the Core accepted
  const group = h("div", { role: "radiogroup", "aria-label": "Permission mode" },
    MODES.map(([value, label, help]) => h("label", { class: "opt" },
      h("input", {
        type: "radio", name: radioName, value, checked: value === mode,
        onchange: async (event: Event) => {
          try {
            await api.post("/api/mode", { mode: value });
            confirmed = value;
          } catch (e) {
            // MF-006: a refused change leaves the confirmed mode selected.
            const radios = (event.target as HTMLInputElement).closest("[role=radiogroup]")
              ?.querySelectorAll<HTMLInputElement>(`input[name="${radioName}"]`) ?? [];
            radios.forEach((radio) => { radio.checked = radio.value === confirmed; });
            report(`Mode not changed: ${(e as Error).message}`);
          }
        },
      }),
      h("span", {}, label, h("small", {}, help)))));
  clear(pop.el,
    h("h4", {}, "Permission mode"), group,
    h("p", { class: "note" }, "Starting a workflow from the paperclip menu is the permission for its steps: "
      + "they are not asked about again. Everything else follows this mode."));
}

/** The workflows a person can start (the paperclip menu's second section). Starting one is the
 *  permission for its own steps; the Core asks nothing more until it finishes and reports only a
 *  problem. `back` returns to the menu from a workflow's input form. */
export function renderWorkflows(pop: Popover, api: Api, queued: string[], pipelines: string[],
                                report: (msg: string) => void,
                                needs: Record<string, Record<string, { type: string }>> = {},
                                radioName = "librarian-workflow", scope = "",
                                back: () => void = () => undefined,
                                conversationSnapshot: () => string = () => ""): HTMLElement[] {
  const extra = pipelines.filter((p) => !queued.includes(p) && !p.startsWith("review-item"));
  const run = async (name: string, inputs: Record<string, string> = {}) => {
    pop.show(false);
    try { await api.post("/api/actions", { name, inputs }); } catch (e) { report((e as Error).message); }
  };
  // Ingesting a folder is a conversation with the Lead first: pick the folder, add
  // anything it should know (all optional), and the Lead asks what to pay attention to, proposes an
  // ordered ingest, and runs the pipeline once the person agrees. Not a gate: nothing here is required
  // but the folder.
  const agentIngest = async () => {
    let known: string[] = [];
    try {
      const out = await api.get("/api/folders");
      known = [...new Set(((out.cards ?? []) as any[]).filter((c) => c.source_root)
        .map((c) => String(c.source_root).split("\\").join("/")))].sort();
    } catch { /* typing or browsing is enough */ }
    const listId = `${radioName}-ingest-folders`;
    const folder = h("input", { type: "text", class: "f", list: listId, id: `${radioName}-ingest-path`,
      "aria-label": "Folder to ingest", placeholder: "Full folder path, e.g. C:/Users/you/Documents/Research" }) as HTMLInputElement;
    const notes = h("textarea", { class: "f", rows: 4, id: `${radioName}-ingest-notes`,
      "aria-label": "Anything the librarian should consider",
      placeholder: "Optional: what this work is, what to prioritise or leave out, which subfolders are external research…" }) as HTMLTextAreaElement;
    const note = h("p", { class: "note", role: "status" });
    folder.addEventListener("input", () => { note.textContent = ""; });
    clear(pop.el, h("h4", {}, "Ingest a folder with the librarian"),
      h("p", { class: "note" }, "The librarian looks at the folder, asks what to pay attention to, proposes an order, "
        + "and runs the ingest once you agree. Approving the sources and starting the batch stay yours."),
      h("label", { class: "f", for: folder.id }, "Folder"), folder,
      h("datalist", { id: listId }, known.map((p) => h("option", { value: p }))),
      browseButton(api, folder, note, "Choose the folder to ingest"), note,
      h("label", { class: "f", for: notes.id }, "Anything it should know first"), notes,
      h("div", { class: "row2" },
        h("button", { class: "primary", onclick: async () => {
          const path = cleanPath(folder.value);
          if (!path) { note.textContent = "Choose the folder first."; folder.focus(); return; }
          try { await api.post("/api/chat/ingest", { path, notes: notes.value }); pop.show(false); }
          catch (e) { note.textContent = (e as Error).message; }
        } }, "Talk it through with the librarian"),
        h("button", { class: "ghost", onclick: () => back() }, "Back")));
    folder.focus();
  };
  // D1: an action with required inputs (weekly-review's pursuit) asks for
  // them here first; a `project` input is chosen from the library's pursuits.
  const start = (name: string) => async () => {
    if (name === "ingest-folder") { await agentIngest(); return; }
    const wanted = needs[name];
    if (!wanted || !Object.keys(wanted).length) { await run(name); return; }
    const fields: Record<string, HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement> = {};
    const formError = h("p", { class: "error", role: "alert", hidden: true });
    const clearErr = () => { formError.hidden = true; formError.textContent = ""; };
    const rows = await Promise.all(Object.keys(wanted).map(async (key) => {
      let el: HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement;
      let extraNote: HTMLElement | null = null;
      let labelText = key;
      if (key === "project") {
        labelText = "Pursuit";
        let names: string[] = [];
        try {
          const listing = await api.get("/api/files?dir=Projects");
          names = ((listing.entries ?? []) as any[]).filter((e) => e.kind !== "dir")
            .map((e) => String(e.name).replace(/\.md$/, ""));
        } catch { /* fall back to typing it */ }
        el = names.length
          ? h("select", { class: "f" }, names.map((n) => h("option", { value: n }, n))) as HTMLSelectElement
          : h("input", { type: "text", class: "f", placeholder: "the pursuit's name" }) as HTMLInputElement;
        if (!names.length) {
          extraNote = h("p", { class: "note" },
            "No pursuits exist in this library yet. Ask the librarian to create a project first, or enter an existing pursuit name.");
        }
      } else if (key === "path" || key === "folder" || key === "root") {
        // A folder: pasted from Explorer ("Copy as path"), or one the library already has attached.
        let known: string[] = [];
        try {
          const out = await api.get("/api/folders");
          known = [...new Set(((out.cards ?? []) as any[]).filter((c) => c.source_root)
            .map((c) => String(c.source_root).split("\\").join("/")))].sort();
        } catch { /* typing it is enough */ }
        const listId = `${radioName}-folders-${name}`;
        el = h("input", { type: "text", class: "f", list: listId,
          placeholder: "Full folder path, e.g. C:/Users/you/Documents/Research (Explorer: Copy as path)" }) as HTMLInputElement;
        const options = h("datalist", { id: listId }, known.map((p) => h("option", { value: p })));
        el.id = `${radioName}-queue-${name}-${key}`;
        el.addEventListener("input", clearErr);
        fields[key] = el;
        const note = h("p", { class: "note", role: "status" });
        return h("div", {}, h("label", { class: "f", for: el.id }, "Folder"), el, options,
          browseButton(api, el as HTMLInputElement, note, "Choose the folder to ingest"), note);
      } else if (name === "review-conversation" && key === "text") {
        labelText = "Conversation excerpt or topic";
        const snapshot = conversationSnapshot();
        el = h("textarea", { class: "f", rows: 4,
          placeholder: "Paste conversation text or describe the topic to find relevant sources…" }) as HTMLTextAreaElement;
        el.value = snapshot;
        extraNote = h("p", { class: "note" }, snapshot
          ? "Pre-filled from your recent conversation. Edit or narrow it before starting."
          : "No messages in this conversation yet — enter a topic or paste text to match against library sources.");
      } else {
        labelText = key.replace(/_/g, " ");
        el = h("input", { type: "text", class: "f", placeholder: labelText }) as HTMLInputElement;
      }
      el.id = `${radioName}-queue-${name}-${key}`;
      el.addEventListener("input", clearErr);
      el.addEventListener("change", clearErr);
      fields[key] = el;
      return h("div", {}, h("label", { class: "f", for: el.id }, labelText), el, extraNote);
    }));
    clear(pop.el, h("h4", {}, (ACTIONS[name] ?? [name])[0]),
      WORKFLOWS[name] ? h("p", { class: "note" }, WORKFLOWS[name].does) : null,
      WORKFLOWS[name]?.result ? h("p", { class: "note" }, h("strong", {}, "Result: "), WORKFLOWS[name].result) : null,
      rows, formError,
      h("div", { class: "row2" },
        h("button", { class: "primary", onclick: () => {
          clearErr();
          const inputs = Object.fromEntries(Object.entries(fields).map(([k, el]) => [k,
            ["path", "folder", "root"].includes(k) ? cleanPath(el.value) : el.value.trim()]));
          const emptyKey = Object.keys(inputs).find((k) => !inputs[k]);
          if (emptyKey) {
            formError.hidden = false;
            formError.textContent = "Fill in every required field first.";
            fields[emptyKey]?.focus();
            return;
          }
          void run(name, inputs);
        } }, "Start"),
        h("button", { class: "ghost", onclick: () => back() }, "Back")));
  };
  return [
    h("h4", { class: "gap" }, "Run a workflow"), scope ? h("p", { class: "note" }, scope) : null,
    // What it does is the hint (hover or focus); what it leaves behind is always in view.
    ...queued.map((name) => h("button", { class: "menuitem", "data-command": name, onclick: start(name),
      title: workflowHint(name) || undefined },
      COMMANDS[name] ?? (ACTIONS[name] ?? [name])[0],
      WORKFLOWS[name]?.result
        ? h("small", { class: "outcome" }, h("strong", {}, "Result: "), WORKFLOWS[name].result)
        : h("small", {}, (ACTIONS[name] ?? ["", "A pipeline."])[1]))),
    extra.length ? h("h4", { class: "gap" }, "This vault's pipelines") : null,
    // A pipeline this vault holds is not part of the shipped set: it is not trusted to write
    // unasked, so starting it is not the permission for its steps (the mode still asks).
    ...extra.map((name) => h("button", { class: "menuitem", "data-command": name, onclick: start(name),
      title: "Defined in this vault. Its writes still follow your permission mode." },
      COMMANDS[name] ?? name, h("small", {}, "Its writes still follow your permission mode."))),
  ].filter((e): e is HTMLElement => e !== null);
}

// -- the Model tile --------------------------------------------------------------

export interface Tier { provider: string; model: string }

// Vision-capable by name, for models not yet profiled (a profile's modality wins).
const VISION = /(-vl\b|vl-|vision|ocr|gemma-[34]|qwen3\.[5-9]|llama-4|pixtral|llava|inkling|glimmer)/i;
// Embedding models by name (the catalogue profiles none yet).
const EMBED = /(bge|embed|e5-|gte-|nomic|minilm|mpnet|potion|jina|arctic)/i;
// A chat role (Lead, Notes, Small tasks) needs a model that chats. The catalogue also lists
// embedding, image, video and speech models; offering them as a Lead assigns one that cannot
// answer. A profile's modality wins; unprofiled models are judged by name.
const NOT_CHAT_MODALITY = /Embedding|Speech|Audio|Text_To_Image|Text_To_Video|Image_To_Image|Image_To_Video|Video/i;
const NOT_CHAT_NAME = /(^|\/)(bge|embed|e5-|gte-|nomic|minilm|mpnet|jina|arctic)|bria\/|pixverse|lightricks|seedream|seedance|[-_\/](t2v|i2v|t2i)([-_.\/]|$)|image-max|p-image|p-video|asr|whisper|voxtral|transcrib|tts|kokoro|chatterbox|orpheus|higgs/i;
const isChatModel = (m: any): boolean => m.profile?.modality ? !NOT_CHAT_MODALITY.test(String(m.profile.modality))
  : !NOT_CHAT_NAME.test(String(m.id));
/** Oracle and Repair are chat-model roles kept in the role routes, not service slots (M4). */
const ROLE_SLOTS = new Set(["oracle", "repair"]);

const SLOT_KIND: Record<string, { label: string; fits: (m: any) => boolean }> = {
  ocr: { label: "Vision models", fits: (m) => m.profile?.modality === "Image_To_Text" || VISION.test(String(m.id)) },
  embeddings: { label: "Embedding models", fits: (m) => m.profile?.modality === "Embeddings" || EMBED.test(String(m.id)) },
  tts: { label: "Speech models", fits: (m) => m.profile?.modality === "Text_To_Speech" || /tts|kokoro|chatterbox|orpheus|speech|higgs/i.test(String(m.id)) },
  stt: { label: "Speech-recognition models", fits: (m) => m.profile?.modality === "Speech_To_Text" || /asr|whisper|voxtral|speech[ _-]?recognition|transcrib/i.test(String(m.id)) },
};

export class ModelTile {
  private listings = new Map<string, any>();
  /**
   * Route evidence is deliberately separate from the provider listings.  A
   * listing says what an endpoint returned; readiness says whether the Core
   * can safely use that exact route for the current profile.  Older Cores do
   * not expose this endpoint, so its absence must not make the picker fail.
   */
  private readiness = new Map<string, any>();
  private readinessAvailable = false;
  private coreReadiness: any = null;
  private readinessEpoch = 0;
  private refreshEpoch = 0;
  private loading = false;
  private filter = "";
  private toast = "";
  private press: number | undefined;
  // R10: a lead the completion suite (M0) has not qualified waits here for the person's
  // recorded "use it anyway", instead of being taken silently.
  private pendingLead: { tiers: Tier[]; lead: string } | null = null;
  // R17: the same tile, choosing one service model (slot 4 OCR, ...) instead of the tiers.
  private slot: { name: string; label: string; done: () => void; current?: Tier; role?: number } | null = null;
  private showAll = false;
  private expandedProviders = new Set<string>();
  private recentKey(): string { return "recent." + (this.slot?.role ?? this.slot?.name ?? "chat"); }
  private recordRecent(provider: string, model: string): void {
    try { const key = this.recentKey(), rows: string[] = JSON.parse(preference(key,"[]"));
      remember(key, JSON.stringify([provider + "/" + model,...rows.filter(x => x !== provider + "/" + model)].slice(0,5)));
    } catch { /* A browser preference must not prevent assignment. */ }
  }

  startSlot(name: string, label: string, done: () => void, current?: Tier, role?: number): void {
    this.pendingLead = null;
    this.slot = { name, label, done, current, role };
    this.showAll = false;
    this.filter = "";
    this.toast = "";
    this.loading = true;
    this.render();
  }

  cancelSlot(): boolean {
    if (!this.slot) return false;
    const done = this.slot.done; this.endSlot(); done(); return true;
  }

  dispose(): void { window.clearTimeout(this.press); this.endSlot(); }

  endSlot(): void { this.slot = null; this.pendingLead = null; this.filter = ""; }

  /** Right-click on the slot's own model: the slot is emptied (never filled by a chat
   *  model - R17). */
  private async clearSlot(): Promise<void> {
    const slot = this.slot!;
    try {
      if (ROLE_SLOTS.has(slot.name)) await this.api.post("/api/routes/role", { role: slot.name, route: null });
      else await this.api.post("/api/services", { slot: slot.name, provider: "", model: "" });
      this.slot = null;
      slot.done();
    } catch (e) {
      this.toast = (e as Error).message;
      this.render();
    }
  }

  private async pickSlot(provider: string, model: string): Promise<void> {
    const slot = this.slot!;
    if (slot.role !== undefined) {
      const tiers = [...this.tiers()];
      const entry = this.listings.get(provider)?.models?.find((m: any) => m.id === model);
      if (slot.role > tiers.length) this.toast = "Choose the preceding role first.";
      else if (slot.role === 0 && entry?.profile?.tool_calling === false) this.toast = "This model does not support the tools required to lead.";
      else {
        tiers[slot.role] = { provider, model };
        if (await this.save(tiers)) { this.recordRecent(provider, model); this.endSlot(); slot.done(); return; }
      }
      this.render();
      return;
    }
    try {
      if (ROLE_SLOTS.has(slot.name)) await this.api.post("/api/routes/role", { role: slot.name, route: { provider, model } });
      else await this.api.post("/api/services", { slot: slot.name, provider, model });
      this.recordRecent(provider,model);
      this.slot = null;
      slot.done();
    } catch (e) {
      this.toast = (e as Error).message;
      this.render();
    }
  }

  constructor(private pop: Popover, private api: Api, private tiers: () => Tier[],
              private keysSaved: () => Record<string, boolean>,
              private setTiers: (tiers: Tier[]) => void = () => {}) {}

  async refresh(): Promise<void> {
    const refreshId = ++this.refreshEpoch;
    this.loading = true;
    this.render();
    const saved = this.keysSaved();
    await Promise.all(Object.keys(PROVIDERS).map(async (p) => {
      if (p !== "local" && !saved[p]) {
        this.listings.set(p, { status: "no key", models: [] });
        return;
      }
      try { this.listings.set(p, await this.api.get(`/api/models?provider=${p}`)); }
      catch (e) { this.listings.set(p, { status: "error", error: (e as Error).message, models: [] }); }
    }));
    if (refreshId !== this.refreshEpoch) return;
    this.loading = false;
    this.render();
    const epoch = ++this.readinessEpoch;
    void this.refreshReadiness(epoch);
  }

  private async refreshReadiness(epoch: number): Promise<void> {
    const readiness = await this.api.get("/api/routes/readiness").catch(() => null);
    if (epoch !== this.readinessEpoch) return;
    this.readiness.clear();
    this.readinessAvailable = !!readiness;
    this.coreReadiness = readiness?.core ?? readiness?.workflow ?? null;
    const routes = Array.isArray(readiness?.routes) ? readiness.routes : [];
    for (const row of routes) {
      if (!row || typeof row !== "object") continue;
      const provider = String(row.host_id ?? row.provider ?? row.host ?? "");
      const model = String(row.model ?? row.model_id ?? "");
      if (provider && model) this.readiness.set(`${provider}\u0000${model}`, row);
    }
    if (this.pop.open) this.render();
  }

  private routeReadiness(provider: string, model: string): any {
    return this.readiness.get(`${provider}\u0000${model}`) ?? null;
  }

  private readinessText(value: unknown, good: string, bad: string, pending: string): string {
    const state = value && typeof value === "object"
      ? (value as Record<string, unknown>).ok ?? (value as Record<string, unknown>).status ?? (value as Record<string, unknown>).state
      : value;
    if (state === true || state === "pass" || state === "ready" || state === "passed") return good;
    if (state === false || state === "fail" || state === "blocked" || state === "error") return bad;
    return pending;
  }

  private readinessChips(provider: string, model: string): HTMLElement | null {
    // Chat qualification is not evidence for OCR/speech/embedding contracts.
    if (this.slot && this.slot.role === undefined) return null;
    const row = this.routeReadiness(provider, model);
    if (!row) return null;
    const tiers = this.tiers();
    const selected = tiers.findIndex((t) => sameHost(t.provider, provider) && t.model === model);
    const role = ["lead", "scribe", "clerk"][this.slot?.role ?? (selected >= 0 ? selected : Math.min(tiers.length, 2))];
    const evidence = row.qualification_by_role?.[role]
      ?? (row.role === role ? row.qualification : null);
    const qualification = evidence?.status ?? "evidence pending";
    const workflow = row.core_workflow ?? row.workflow_ready ?? row.workflow;
    const fixture = row.fixture_preflight ?? row.fixture_ready;
    const health = row.host_health && typeof row.host_health === "object"
      ? row.host_health.status : (row.host_health ?? row.health);
    const workflowLabel = this.readinessText(workflow, "walk ready", "walk blocked", "walk unchecked");
    const fixtureLabel = this.readinessText(fixture, "fixtures ready", "fixture issue", "fixtures unchecked");
    const healthLabel = this.readinessText(health, "host ready", "host issue", "host unchecked");
    const labels = [
      `${role}: ${String(qualification).replace(/_/g, " ")}`,
      evidence?.freshness && !["current", "missing"].includes(evidence.freshness)
        ? `${role}: ${String(evidence.freshness).replace(/_/g, " ")}` : "",
      row.active_task && row.role !== role
        ? `${row.task_profile} task: ${String(row.qualification?.status ?? "evidence pending").replace(/_/g, " ")}` : "",
      row.binding_errors?.[role] ? `${role}: route unavailable` : "",
      workflowLabel === "walk blocked" ? workflowLabel : "",
      fixtureLabel === "fixture issue" ? fixtureLabel : "",
      healthLabel === "host issue" ? healthLabel : "",
    ];
    const fullBreakdown = [String(row.detail ?? row.reason ?? row.advisory ?? ""), workflowLabel, fixtureLabel, healthLabel]
      .filter(Boolean).join(" · ");
    return h("div", { class: "readiness", title: fullBreakdown },
      labels.filter((value, index, all) => value && all.indexOf(value) === index)
        .map((value) => h("span", { class: `readiness-chip ${/blocked|issue|experimental|unavailable|stale/i.test(value) ? "warn" : ""}` }, value)));
  }

  private readinessSummary(): HTMLElement | null {
    if (!this.readinessAvailable) return null;
    const value = this.coreReadiness;
    const status = value && typeof value === "object" ? (value.ok ?? value.status ?? value.state) : value;
    const good = status === true || status === "pass" || status === "ready" || status === "passed";
    const label = good ? "Core workflow checks ready" : status ? `Core workflow: ${String(status).replace(/_/g, " ")}`
      : "Core workflow evidence available";
    const detail = value && typeof value === "object" ? String(value.detail ?? value.reason ?? "") : "";
    return h("p", { class: `route-summary${good ? "" : " warn"}`, title: detail || undefined }, label,
      !good && detail ? h("span", { class: "dim" }, ` · ${detail}`) : null);
  }

  private async save(tiers: Tier[], override = ""): Promise<boolean> {
    try {
      const consent = override ? { override } : {};
      const saved = this.slot?.role === 0
        ? await this.api.post("/api/lead", { route: tiers[0], ...consent })
        : await this.api.post("/api/tiers", { tiers, ...consent });
      this.pendingLead = null;
      // Update local state immediately rather than waiting on the
      // `tiers_changed` broadcast to echo back: that event exists to sync
      // *other* tabs, and this tab's own render must not depend on a round
      // trip through the event stream landing before the caller's own
      // `render()` runs, or a picked model can briefly (or, under load,
      // not-so-briefly) look unpicked to this same click's own next step.
      this.setTiers(saved.tiers ?? tiers);
      void this.refreshReadiness(++this.readinessEpoch);
      return true;
    } catch (e) {
      const body = ((e as ApiError).body ?? {}) as Record<string, unknown>;
      if (body.needs_override) this.pendingLead = { tiers, lead: String(body.lead ?? "") };
      this.toast = (e as Error).message;
      return false;
    }
  }

  private overridePrompt(): HTMLElement | null {
    const pending = this.pendingLead;
    if (!pending) return null;
    const reason = h("input", { type: "text", "aria-label": "Why use it anyway",
      value: "chosen before the completion suite had run" }) as HTMLInputElement;
    return h("div", { class: "warn", role: "alert" },
      h("p", {}, this.toast),
      h("div", { class: "row2 tight" }, reason,
        h("button", { class: "primary", onclick: async () => {
          this.toast = "";
          if (await this.save(pending.tiers, reason.value.trim() || "chosen by the person") && this.slot?.role !== undefined) {
            const done = this.slot.done; this.endSlot(); done(); return;
          }
          this.render();
        } }, "Use it as lead anyway"),
        h("button", { class: "ghost", onclick: () => {
          this.pendingLead = null;
          this.toast = "";
          this.render();
        } }, "Choose another")));
  }

  private async clearAll(): Promise<void> {
    // MF-006: say it was cleared only once the Core accepted it.
    if (await this.save([])) this.toast = "Selection cleared. Click models in order again.";
    this.render();
  }

  private async pick(provider: string, model: string): Promise<void> {
    if (this.slot) return this.pickSlot(provider, model);
    const tiers = this.tiers();
    const at = tiers.findIndex((t) => sameHost(t.provider, provider) && t.model === model);
    const entry = ((this.listings.get(provider)?.models ?? []) as any[]).find((m) => m.id === model);
    if (at >= 0) {
      this.toast = `${model} is tier ${at + 1}. Right-click it, press Delete, or use Clear selection to start again.`;
    } else if (tiers.length >= 3) {
      this.toast = "All three tiers are chosen. Clear the selection to start again.";
    } else if (tiers.length === 0 && entry?.profile && entry.profile.tool_calling === false) {
      // Only a profiled "no" blocks leading; an unprofiled model is given the benefit of the doubt.
      this.toast = `${model} can't lead a session: it is profiled as not supporting tool calling. It can still be chosen as tier 2 or 3.`;
    } else {
      const next = [...tiers, { provider, model }];
      this.toast = next.length === 1
        ? "Only tier 1 is chosen, so it also writes notes and runs small tasks. A small tier 3 is usually more reliable on closed questions."
        : "";
      await this.save(next);
    }
    this.render();
  }

  private async profile(provider: string, model: string): Promise<void> {
    this.toast = `Profiling ${model}…`;
    this.render();
    try {
      const out = await this.api.tool("ingest", { ref: `model:${provider}:${model}` });
      if (out.error) throw new Error(String(out.detail ?? out.error));
      this.toast = out.status === "already_held"
        ? `${model} is already catalogued.`
        : `${model} is staged for review — accept it under Staging to finish profiling it.`;
    } catch (e) {
      this.toast = `Could not profile ${model}: ${(e as Error).message}`;
    }
    await this.refresh();
  }

  render(): void {
    const tiers = this.tiers();
    const slots = [0, 1, 2].map((i) => {
      const t = tiers[i];
      const fallback = !t && i > 0 && tiers.length ? `uses tier ${Math.min(i, tiers.length)}` : "not chosen";
      return h("span", { class: "slot", title: t ? "Right-click to clear the chosen models" : "",
        oncontextmenu: (e: Event) => { if (tiers.length) { e.preventDefault(); void this.clearAll(); } } },
        h("span", { class: "badge" }, String(i + 1)),
        t ? `${t.model} · ${PROVIDERS[t.provider] ?? t.provider}` : h("span", { class: "dim" }, fallback),
        h("span", { class: "dim" }, ` · ${ROLES[i]}`));
    });
    const filter = h("input", {
      type: "search", placeholder: "Filter by name or description, e.g. tool calling, long horizon, 1m ctx",
      "aria-label": "Filter models", value: this.filter,
      oninput: (e: Event) => { this.filter = (e.target as HTMLInputElement).value; this.renderGrids(grids); },
    });
    const grids = h("div", {});
    if (this.slot) {
      const slot = this.slot;
      const quick = preference("model-view") === "quick";
      let recent: string[] = []; try { recent = JSON.parse(preference(this.recentKey(),"[]")); } catch { /* first use */ }
      const recentOptions = Object.keys(PROVIDERS).flatMap(p => (this.listings.get(p)?.models ?? [])
        .filter((m:any) => recent.includes(p + "/" + m.id)).map((m:any) => h("button",{class:"ghost",onclick:()=>this.pick(p,m.id)}, m.id + " · " + PROVIDERS[p])));
      clear(this.pop.el,
        h("div", { class: "tierbar" }, h("strong", {}, `Choose the ${slot.label} model`),
          h("span", { class: "dim" }, this.showAll ? "Every model is listed. Click one."
            : slot.role !== undefined ? "Chat models are listed (embedding, image, video and speech models are hidden). Click one."
            : `${SLOT_KIND[slot.name]?.label ?? "Matching models"} are listed (by profile, or by name). Click one.`),
          h("button", { class: "ghost", onclick: () => { this.showAll = !this.showAll; this.render(); } },
            this.showAll ? (slot.role !== undefined ? "Chat models only" : `${SLOT_KIND[slot.name]?.label ?? "Matching models"} only`) : "Show all"),
          h("button", { class: "ghost", onclick: () => { this.endSlot(); slot.done(); } }, "Back to Settings")),
        h("button", {class:"ghost",onclick:()=>{remember("model-view",quick ? "detailed":"quick");this.render();}},quick ? "Compare all models" : "Quick selection"),
        quick ? h("div",{},h("h4",{},"Recently assigned to this role"),recentOptions.length ? recentOptions : h("p",{},"No recent selection is available. Choose Compare all models.")) : null,
        slot.role !== undefined ? this.overridePrompt() : null,
        slot.role === undefined && slot.current?.model ? h("p", { class: "dim" }, `Now: ${slot.current.model}. Right-click it to empty the slot.`) : null,
        this.toast ? h("div", { class: "toast", role: "status" }, this.toast) : null,
        quick ? null : filter, quick ? null : grids);
      if (!quick) this.renderGrids(grids);
      return;
    }
    clear(this.pop.el,
      h("div", { class: "tierbar" }, h("strong", {}, "Chat models"),
        h("span", { class: "dim" }, "Click in order: 1 leads, 2 writes notes, 3 does small tasks. Right-click a chosen model, or a tier, to clear all.")),
      h("div", { class: "tierbar" }, slots,
        tiers.length ? h("button", { class: "ghost", onclick: () => this.clearAll() }, "Clear selection") : null),
      this.readinessSummary(),
      tiers.length < 3 ? h("p", { class: "note" }, `Choosing slot ${tiers.length + 1} (${ROLES[tiers.length]}): `
        + `models whose profile recommends them for it are listed first.`) : null,
      this.pendingLead ? this.overridePrompt()
        : this.toast ? h("div", { class: "toast", role: "status" }, this.toast) : null,
      filter, grids,
      h("h4", {}, "OCR · Text to speech · Embeddings · Speech to text"),
      h("p", { class: "note locked" }, "These have their own assignments in Settings → Models & services, each chosen with this same tile and kept with the library."),
      h("p", { class: "note" }, "Models come from each provider's live listing. A profiled model (a Source of kind model) shows its suggested tier and best-for tags (a first guess to confirm or correct), plus context, price and tool calling; an unprofiled one can be profiled, which stages it for your review like any other source. The adapter line is protocol evidence, not a reliability verdict: run the route probe before treating an unverified tool path as ready."));
    this.renderGrids(grids);
  }

  private renderGrids(host: HTMLElement): void {
    if (this.loading && this.listings.size === 0) {
      clear(host, h("p", { class: "dim" }, "Loading models…"));
      return;
    }
    const tiers = this.tiers();
    // Every word must appear in the card: its id and what its profile says (tier, best-for
    // tags, context, price, tool calling) - "long horizon tool calling" narrows by both.
    const words = this.filter.toLowerCase().split(/\s+/).filter(Boolean);
    const matches = (m: any) => {
      const text = `${m.id} ${profileMeta(m)} ${adapterMeta(m)}`.toLowerCase().replace(/_/g, " ");
      return words.every((w) => text.includes(w));
    };
    // The slot being chosen next (1 leads, 2 notes, 3 small tasks): its recommended models
    // first, each marked (the profile's suggested tier).
    const next = this.slot || tiers.length >= 3 ? 0 : tiers.length + 1;
    const recommended = (m: any) => next > 0 && String(m.profile?.suggested_tier ?? "") === `Tier_${next}`;
    clear(host, Object.entries(PROVIDERS).map(([p, label]) => {
      const listing = this.listings.get(p) ?? { status: "…", models: [] };
      const models = orderModels((listing.models as any[]).filter(matches)
        .filter((m) => this.showAll || (this.slot && SLOT_KIND[this.slot.name] ? SLOT_KIND[this.slot.name].fits(m) : isChatModel(m))), next);
      const isChosen = (m: any) => this.slot
        ? (sameHost(this.slot.current?.provider, p) && this.slot.current?.model === m.id)
        : tiers.some((t) => sameHost(t.provider, p) && t.model === m.id);
      const isFeatured = (m: any) => isChosen(m) || recommended(m) || !!m.profile || m.profiling === "queued";
      const expanded = !!this.filter.trim() || this.expandedProviders.has(p);
      const featured = models.filter(isFeatured);
      const unprofiled = models.filter((m) => !isFeatured(m));
      const folded = !expanded && unprofiled.length > 15;
      const shown = folded ? [...featured, ...unprofiled.slice(0, 12)] : models.slice(0, 60);
      const hiddenCount = folded ? unprofiled.length - 12 : Math.max(0, models.length - 60);
      const status = listing.status === "ready" ? `${listing.models.length} model${listing.models.length === 1 ? "" : "s"}`
        : listing.status === "no key" ? "no key saved (Settings → Providers & keys)"
        : listing.status === "offline" ? "offline: the local server is not running"
        : listing.error ? `error: ${listing.error}` : listing.status;
      return h("section", { class: "model-provider" },
        h("h4", {}, h("span", { class: `dot ${listing.status === "ready" ? "" : listing.status === "no key" ? "nokey" : "off"}` }), `${label} · ${status}`),
        shown.length ? h("div", { class: "model-grid" }, shown.map((m) => {
          // In a service slot, "chosen" is the slot's own model; otherwise its tier.
          const inSlot = sameHost(this.slot?.current?.provider, p) && this.slot?.current?.model === m.id;
          const at = this.slot ? (inSlot ? 0 : -1)
            : tiers.findIndex((t) => sameHost(t.provider, p) && t.model === m.id);
          const clear = () => this.slot?.role !== undefined ? undefined : (this.slot ? this.clearSlot() : this.clearAll());
          const rec = at < 0 && recommended(m);
          const readiness = this.readinessChips(p, String(m.id));
          const adapterTip = adapterMeta(m);
          const adapterCue = adapterNote(m);
          let dragged = false, held = false;
          const card = h("button", {
            class: `model-card${at >= 0 ? " sel" : ""}${rec ? " rec" : ""}`, "aria-pressed": at >= 0 ? "true" : "false",
            title: (this.slot?.role !== undefined ? adapterTip
              : at >= 0 ? (this.slot ? "Right-click (or Delete) to empty this slot"
                : "Right-click (or Delete) to clear the chosen models")
              : m.profile && m.profile.tool_calling === false
              ? "Profiled as not supporting tool calling: can still be chosen as tier 2 or 3"
              : adapterTip) || undefined,
            onclick: (e: Event) => { if (held || dragged) { held = dragged = false; e.preventDefault(); return; } void this.pick(p,m.id); },
            oncontextmenu: (e: Event) => { if (at >= 0) { e.preventDefault(); void clear(); } },
            onkeydown: (e: Event) => { if (at >= 0 && (e as KeyboardEvent).key === "Delete") void clear(); },
            ontouchstart: () => { held = dragged = false; window.clearTimeout(this.press);
              if (at >= 0) this.press = window.setTimeout(() => { held = true; if (card.isConnected && this.pop.open) void clear(); },600); },
            ontouchmove: () => { dragged = true; window.clearTimeout(this.press); },
            ontouchcancel: () => { dragged = true; window.clearTimeout(this.press); },
            ontouchend: () => window.clearTimeout(this.press),
          },
          at >= 0 && !this.slot ? h("span", { class: "badge" }, String(at + 1)) : null,
          h("div", { class: "model-name" }, m.id), h("div", { class: "model-meta" }, profileMeta(m)),
          adapterCue ? h("div", { class: "model-meta", title: adapterTip }, adapterCue) : null,
          readiness,
          rec ? h("div", { class: "rec-label" }, `Recommended for slot ${next}`) : null);
          return h("div", { class: "model-card-wrap" }, card,
            // "local" has no public listing page to profile from (see MODEL_PAGES
            // server-side); offering the action there would only fail loudly.
            p !== "local" && !m.profile && m.profiling !== "queued"
              ? h("button", { class: "profile-link",
                  onclick: () => void this.profile(p, m.id) }, "Profile this model")
              : null);
        })) : null,
        folded ? h("p", { class: "note" },
          h("button", { type: "button", class: "ghost", onclick: () => { this.expandedProviders.add(p); this.renderGrids(host); } },
            `Show ${hiddenCount} more models from ${label}`),
          " or type to filter.")
          : models.length > 60 ? h("p", { class: "note" }, `${models.length - 60} more: type to filter.`) : null);
    }));
  }
}

// -- Sessions --------------------------------------------------------------------

// -- Libraries -----------------------------------------------------------------

/** Switch library in place, like switching vaults in Obsidian: the same app
 *  loads another library, and the one it leaves retires in the background.
 *  If the open library still has work running, ask before switching - that
 *  work then finishes where it started, and its threads stay resumable. */
export async function renderLibraries(pop: Popover, api: Api, current: string,
                                      onSwitched?: () => Promise<void> | void): Promise<void> {
  clear(pop.el, h("p", { class: "dim" }, "Loading libraries…"));
  const status = h("p", { class: "note", role: "status" });
  const go = async (path: string, force = false): Promise<void> => {
    clear(status, `Opening ${path}…`);
    try {
      await api.post("/api/library/switch", { path, force });
      pop.show(false);
      if (onSwitched) await onSwitched();
    } catch (e) {
      const err = e as ApiError;
      const running = err.body?.running as Record<string, unknown> | undefined;
      if (err.status === 409 && running) {
        const parts = [running.turn ? "a reply in progress" : "",
          Array.isArray(running.actions) && running.actions.length ? `${running.actions.length} workflow(s) running` : "",
          running.waiting_on_person ? `${running.waiting_on_person} question(s) waiting for you` : ""].filter(Boolean);
        clear(status, `${current} still has ${parts.join(", ")}. `,
          h("button", { class: "ghost", onclick: () => void go(path, true) }, "Switch anyway"),
          // MF-006: the work keeps running, but its outcome is not reported
          // here - it may still fail. Say so rather than promise completion.
          h("small", {}, ` Its running work keeps going in the background, but this window will not show whether`
            + ` it succeeds or fails; switch back to ${current} to check. Unanswered questions time out`
            + ` and park their thread, so it can be resumed later.`));
      } else {
        clear(status, h("span", { class: "error" }, err.message));
      }
    }
  };
  try {
    const out = await api.get("/api/libraries");
    const rows = (out.libraries ?? []) as { path: string; name: string; last_opened: string; current: boolean; missing: boolean }[];
    const path = h("input", { type: "text", class: "f", placeholder: "A library's folder, e.g. D:\\Libraries\\History",
      "aria-label": "Library folder path" }) as HTMLInputElement;
    path.addEventListener("keydown", (e) => { if (e.key === "Enter" && path.value.trim()) void go(path.value.trim()); });
    const nameCounts = new Map<string, number>();
    for (const l of rows) nameCounts.set(l.name, (nameCounts.get(l.name) ?? 0) + 1);
    const shortPath = (p: string) => {
      const parts = String(p ?? "").split(/[\\/]+/).filter(Boolean);
      return parts.length > 2 ? `…/${parts.slice(-2).join("/")}` : String(p ?? "");
    };
    clear(pop.el,
      h("h4", {}, "Libraries"),
      rows.length ? h("div", { class: "libraries-list" }, rows.map((l) => {
        const dup = (nameCounts.get(l.name) ?? 0) > 1;
        const meta = [l.missing ? "folder missing" : `opened ${when(l.last_opened)}`,
          dup ? shortPath(l.path) : ""].filter(Boolean).join(" · ");
        return h("div", { class: "libraries-row" },
          h("button", { class: "libraries-pick", disabled: l.current || l.missing, title: l.path,
            onclick: () => void go(l.path) },
            h("strong", {}, `${l.current ? "✓ " : ""}${l.name}`),
            h("small", {}, meta)),
          l.current ? null : h("button", { class: "icon-btn", title: "Remove from this list (the library itself is untouched)",
            "aria-label": `Forget ${l.name}`, onclick: async (event: Event) => {
              // MF-006: a refused Forget keeps the row and says why.
              const button = event.currentTarget as HTMLButtonElement;
              button.disabled = true;
              try {
                await api.post("/api/libraries/forget", { path: l.path });
              } catch (e) {
                button.disabled = false;
                clear(status, h("span", { class: "error" }, `${l.name} was not forgotten: ${(e as Error).message}`));
                return;
              }
              void renderLibraries(pop, api, current, onSwitched);
            } }, "✕"));
      }))
        : h("p", { class: "dim" }, "Only this library so far."),
      h("h4", { class: "gap" }, "Open another library"),
      h("div", { class: "row2 tight" }, path,
        h("button", { class: "ghost", onclick: () => path.value.trim() && void go(path.value.trim()) }, "Open")),
      h("small", { class: "dim" }, "One library per domain; projects live inside it as pursuits."),
      status);
  } catch (e) {
    clear(pop.el, h("p", { class: "error" }, `Could not list libraries: ${(e as Error).message}`));
  }
}

/** The open library's threads. Each library keeps its own (`.librarian/sessions` in its
 *  folder), so the heading names the library: another library's threads are opened by
 *  switching to it. */
export async function renderSessions(pop: Popover, api: Api, attach: (id: string) => void,
                                     reset: () => void, library = "this library",
                                     libraryPath = ""): Promise<void> {
  clear(pop.el, h("p", { class: "dim" }, "Loading threads…"));
  try {
    const out = await api.tool("list_sessions");
    const rows = (out.sessions ?? []) as any[];
    const sort = h("select", {"aria-label":"Sort sessions"}, h("option",{value:"created"},"Newest created"), h("option",{value:"parked"},"Parked first")) as HTMLSelectElement;
    sort.value = preference("session-order","created");
    const purposeLabel: Record<string, string> = {
      apply: "Work", explore: "Explore", learn: "Learn", add_project: "New pursuit",
      start_pursuit: "Start pursuit", suggest: "Suggest", add_capability: "Capability", audited: "Audited",
    };
    const phaseLabel: Record<string, string> = {
      frame: "Frame", need: "Need", search: "Search", judge: "Judge", synthesise: "Synthesise",
      check_out: "Wrap up", check_in: "Check in", find: "Finding sources",
      plan: "Plan", draft: "Draft", consolidate: "Consolidate", next: "Next steps",
    };
    const paint = () => {
      rows.sort((a,b) => (sort.value === "parked" ? Number(b.status==="parked") - Number(a.status==="parked") : 0) || String(b.opened_at).localeCompare(String(a.opened_at)));
      clear(pop.el,
      h("button", { class: "menuitem", onclick: () => { pop.show(false); reset(); } },
        "New conversation", h("small", {}, "The librarian opens a thread when it needs one.")),
      h("h4", { class: "gap", title: libraryPath ? `Kept in ${libraryPath}` : "" }, `Threads in ${library}`),
      sort,
      rows.length ? rows.map((s) => h("button", {
        class: "menuitem",
        title: s.id ? `Thread ${s.id}` : undefined,
        onclick: () => { pop.show(false); attach(s.id); },
      }, `${s.project || s.question || (purposeLabel[String(s.purpose ?? "")] ?? s.purpose)}`,
        h("small", {}, `${purposeLabel[String(s.purpose ?? "")] ?? s.purpose} · ${s.status} · ${phaseLabel[String(s.phase ?? "")] ?? s.phase} · ${when(s.opened_at)}`),
        // MF-009: opening a halted audit history views it; it does not resume it.
        s.audit_history ? h("small", { class: "warn-text" },
          ` · read-only ${s.audit_history} audit history`) : null))
        : h("p", { class: "dim" }, "No threads in this library yet."),
      h("small", { class: "dim" }, "Another library's threads are under that library: switch to it from the library menu."));
    };
    sort.onchange = () => {remember("session-order",sort.value);paint();sort.focus();};
    paint();
  } catch (e) {
    clear(pop.el, h("p", { class: "error" }, `Could not list threads: ${(e as Error).message}`));
  }
}
