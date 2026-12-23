import { preference, remember } from "./commands";
// Beside the chat: staging review (each draft beside its evidence), search, and
// a note reader. Every button here is the person's own decision, sent as a tool
// call at their tier.

import type { Api } from "./api";
import { WorkBoard } from "./work";
import { clear, h, cls, sel } from "./dom";
import { inline, render } from "./markdown";
import { folderReview } from './folders';

/** A person's Source draft, carried over an explicit reload after a stale-revision refusal. */
type KeptDraft = { bottom_line: string; what_it_solves: string; reason: string };

// A model's `best_for`/`suggested_tier` are a clerk's first guess, not a
// measurement (see Note Content Model.md) - a person edits them here the
// same way they edit a drafted Bottom Line.
const BEST_FOR_TAGS = ["Talking_Fast", "Long_Conversations", "Small_Coding_Tasks",
  "Large_Coding_Tasks", "Long_Horizon_Tasks"];
const TIERS = ["Tier_1", "Tier_2", "Tier_3"];
const untag = (s: string) => s.replace(/_/g, " ");

// Sources a person may approve, or defer, by ticking several in the list (MF-034b).
const APPROVABLE = ["staged", "deferred", "failed", "partial"];
const DEFERRABLE = ["staged", "approved", "enriched", "partial"];

// -- staging review ------------------------------------------------------------

export class Staging {
  readonly el = h("div", { class: "view staging" });
  private list = h("div", { class: "items", role: "listbox", "aria-label": "Staged items" });
  private detail = h("div", { class: "detail" });
  private splitEl!: HTMLElement;
  private folderHost = h("section", { class: "folder-host", "aria-label": "Folder purposes", hidden: true });
  private workBoard: WorkBoard;
  workChanged(): void { if (this.kind === "work") this.workBoard.workChanged(); }
  private kind = "source";
  private status = "staged";                  // sources only: which part of their lifecycle
  private selected = "";
  // Shown on every kind while approved sources wait, and while a
  // batch runs; polled only while one runs.
  private banner = h("div", { class: "batch-banner", role: "status" });
  private poll = 0;
  private wasRunning = false;
  // True right after a decision's outcome message is shown, until the person
  // opens something else or explicitly refreshes: an automatic reload (the
  // SSE echo of this same decision, or someone else's) must not wipe it.
  private detailLocked = false;
  // A person's Source draft, kept across an explicit reload after a stale-revision refusal.
  private keptDrafts = new Map<string, KeptDraft>();
  private restoredLibrary = "";
  private positionSavePending = false;
  private statuses: HTMLSelectElement;
  private resumeScroll: number | null = null;
  // Several sources decided at once: the person ticks the ones they mean, never an
  // "approve all", and never opening each in turn. Each ticked item is sent on its
  // own with the revision its row showed, so one that changed since is refused and
  // left untouched while the rest go through.
  private picked = new Set<string>();
  private rows = new Map<string, any>();
  private bulkCount = h("span", { class: "dim" });
  private bulkReason = h("input", { type: "text", placeholder: "Reason, to defer",
    "aria-label": "Reason for deferring the ticked items" }) as HTMLInputElement;
  private bulkApprove = h("button", { type: "button", class: "primary", onclick: () => void this.decideTicked("approve") }) as HTMLButtonElement;
  private bulkDefer = h("button", { type: "button", class: "ghost", onclick: () => void this.decideTicked("defer") }) as HTMLButtonElement;
  private bulkClear = h("button", { type: "button", class: "ghost", onclick: () => {
    this.picked.clear();
    this.list.querySelectorAll<HTMLInputElement>("input[type=checkbox]").forEach(box => { box.checked = false; });
    this.paintBulk();
  } }, "Clear") as HTMLButtonElement;
  private bulkStatus = h("span", { role: "status" });
  private bulk = h("div", { class: "bulk-bar", role: "group", "aria-label": "Decide the ticked sources" },
    this.bulkCount, this.bulkApprove, this.bulkReason, this.bulkDefer, this.bulkClear, this.bulkStatus);
  private bulkStatusFilter = "";
  private hasTickableItems = false;

  private savePosition(): void {
    if (this.resumeScroll !== null) return;
    if (!this.restoredLibrary) {
      // The view can be opened before App.start() has received /api/state. Keep the
      // user's selection in memory until the vault key is known, then persist it.
      this.positionSavePending = true;
      return;
    }
    this.writePosition();
  }

  private writePosition(): void {
    if (!this.restoredLibrary || this.resumeScroll !== null) return;
    try {
      sessionStorage.setItem("librarian.queue." + this.restoredLibrary, JSON.stringify({
        kind:this.kind, status:this.status, selected:this.selected, scroll:this.el.scrollTop,
      }));
      this.positionSavePending = false;
    } catch { /* Storage can be unavailable in an embedded view. */ }
  }

  private restorePosition(): void {
    const key = this.libraryKey();
    if (!key || key === this.restoredLibrary) return;
    this.restoredLibrary = key;
    if (this.positionSavePending) {
      this.writePosition();
      return;
    }
    if (this.pending) return;
    try {
      const saved = JSON.parse(sessionStorage.getItem("librarian.queue." + key) ?? "null");
      if (!saved || !["source","lens","concept","topic","offering","import","folder","work"].includes(saved.kind) ||
          !Array.from(this.statuses.options).some(option => option.value === saved.status)) return;
      this.kind = saved.kind;
      this.statuses.value = this.status = saved.status;
      this.selected = String(saved.selected ?? "");
      this.resumeScroll = Number(saved.scroll) || 0;
      this.paintKinds();
    } catch { /* Old or unavailable preferences can be ignored. */ }
  }

  syncLibraryState(): void { this.restorePosition(); }

  private async finishRestore(ids: string[]): Promise<void> {
    if (this.resumeScroll === null) return;
    const scroll = this.resumeScroll;
    if (this.selected && ids.includes(this.selected)) {
      if (this.kind === "offering") await this.showOffering(this.selected);
      else await this.show(this.selected);
    } else if (this.selected && this.kind !== "offering" && this.kind !== "folder") {
      // The selected card had moved status (accepted, say) while away,
      // and the selection silently vanished. Follow it to its current status instead.
      const moved = this.selected;
      this.resumeScroll = null;
      try {
        const item = await this.api.tool("staging_show", { item_id: moved });
        const status = String(item?.status ?? item?.item?.status ?? "");
        if (!item?.error && status) {
          await this.focusItem(this.kind, moved, status);
          this.detail.prepend(h("p", { class: "note", role: "status" },
            `The card you had open moved to "${status}" while you were away; showing it there.`));
          return;
        }
      } catch { /* gone: fall through and clear the selection */ }
      this.selected = "";
    } else this.selected = "";
    this.resumeScroll = null;
    this.el.scrollTop = scroll;
  }

  private counts?: Record<string, Record<string, number>>;
  private waitingOfferings?: number;
  private listRequest = 0;
  private countsRequest = 0;
  private listLimit = 50;                       // how many rows the list asks for; "Show more" raises it
  private paintKinds: () => void = () => {};
  private evidenceMode = h("select", {"aria-label":"Review evidence layout"}, h("option",{value:"beside"},"Evidence beside draft"), h("option",{value:"demand"},"Evidence on demand")) as HTMLSelectElement;
  private stopped = false;
  dispose(): void { this.workBoard.dispose(); this.stopped = true; window.clearTimeout(this.poll); }

  /** Authorship is a label, never a gate: a file is third_party unless a person says it is theirs. Setting
   *  it moves the label, the paper's graph and its link; the original is never edited (Track G4). */
  private labelControl(item: any): HTMLElement | null {
    if (!item.id || !String(item.file ?? "").toLowerCase().endsWith(".pdf")) return null;
    const label = h("select", { "aria-label": "Authorship label" },
      h("option", { value: "third_party" }, "Someone else's (third party)"),
      h("option", { value: "owner_created" }, "Mine (owner created)")) as HTMLSelectElement;
    const status = h("span", { role: "status", class: "note" });
    const apply = h("button", { type: "button", class: "ghost", onclick: async () => {
      (apply as HTMLButtonElement).disabled = true; status.textContent = "Changing the label…";
      try {
        const out = await this.api.post("/api/sources/label", { id: item.id, label: label.value });
        status.textContent = out.unchanged ? "Already labelled so."
          : `Labelled ${out.label}; the paper ${out.published === "complete" ? "now sits in the matching graph" : "was not republished (" + (out.published ?? "no Geo-Grapher") + ")"}.`;
      } catch (e) { status.textContent = (e as Error).message; }
      finally { (apply as HTMLButtonElement).disabled = false; }
    } }, "Set label");
    return h("p", { class: "note" }, "Who made this file? ", label, " ", apply, " ", status);
  }
  private pending = "";                      // an offering to open once the list loads

  constructor(private api: Api, private openNote: (name: string) => void,
              private currentSession: () => string = () => "",
              private onSessionUpdate: (session: Record<string, any>) => void = () => {},
              private openModels: () => void = () => {}, private onBatch: (event: "start" | "finish") => void = () => {},
              private routeHint: () => string = () => "", private libraryKey: () => string = () => "",
              private findInSearch: (query: string) => void = () => {},
              private onWorkOpen: () => void = () => {},
              private onWorkAdd: () => void = () => {}) {
    this.workBoard = new WorkBoard(this.api, this.onWorkAdd);
    this.workBoard.el.hidden = true;
    const heading = h("strong", {}, "Staging review");
    const intro = h("p", {class:"note"});
    const kinds = h("div", { class: "seg", role: "group", "aria-label": "Kind" });
    const statuses = h("select", { "aria-label": "Which sources", onchange: () => {
      this.status = statuses.value; this.selected = ""; this.listLimit = 50; this.savePosition(); void this.load(true);
    } }, [["staged", "Captured, to review"], ["approved", "Approved, awaiting ingestion"],
          // Every status staging_list accepts is reachable (M1a): processing and accepted items
          // were in the library's counts but could not be listed here.
          ["processing", "Being ingested"],
          ["enriched", "Ingested, ready to accept"], ["partial", "Ingested with gaps"],
          ["queued", "Queued for capture"],
          ["failed", "Failed"], ["deferred", "Deferred"], ["accepted", "Accepted into the library"]]
      .map(([v, label]) => h("option", { value: v }, label))) as HTMLSelectElement;
    this.statuses = statuses;
    this.el.addEventListener("scroll", () => this.savePosition(), {passive:true});
    const sourceWaiting = () => Object.entries(this.counts?.source ?? {}).filter(([status]) =>
      ['queued','staged','approved','partial','enriched','failed','deferred'].includes(status)).reduce((n,[,count])=>n+count,0);
    const paint = () => {
      heading.textContent = this.kind === "work" ? "Work tickets" : "Staging review";
      intro.textContent = this.kind === "work" ? "Plan, review and follow development and research work." : "Review captured material before adding it to this library.";
      const focusedKind = kinds.contains(document.activeElement) ? (document.activeElement as HTMLElement).dataset.kind : "";
      clear(kinds, [["source", "Sources"], ["folder", "Folders"], ["lens", "Lenses"], ["concept", "Concepts"], ["topic", "Topics"], ["offering", "Offerings"], ["import", "From V1"], ["work", "Work"]].map(([v, label]) =>
        h("button", { "data-kind": v, "aria-label": v === "work" ? "Work" : undefined, "aria-pressed": String(this.kind === v), onclick: () => { this.selected = ""; this.kind = v; if (v === "work") this.onWorkOpen(); this.listLimit = 50; this.savePosition(); paint(); void this.load(true); } }, label, v === "work" ? null : h("span", { class: "queue-count", title: v === "source" ? "Sources across all waiting states; choose a filter below" : "Waiting for review" }, String(v === "offering" ? this.waitingOfferings ?? "…" : this.counts ? v === 'source' ? sourceWaiting() : this.counts[v]?.staged ?? 0 : "…")))));
      if (focusedKind) kinds.querySelector<HTMLButtonElement>(`[data-kind="${focusedKind}"]`)?.focus({preventScroll:true});
      scan.style.display = this.kind === "concept" ? "" : "none";
      propose.style.display = this.kind === "topic" ? "" : "none";
      statuses.style.display = this.kind === "source" ? "" : "none";
      add.style.display = this.kind === "source" ? "" : "none";
      this.evidenceMode.style.display = ["folder", "work"].includes(this.kind) ? "none" : "";
      if (this.kind !== "source") { addForm.hidden = true; add.setAttribute("aria-expanded", "false"); }
    };
    const propose = h("button", { class: "ghost", title: "Group the library's sources into topics, staged here for you to accept",
      onclick: async () => {
        clear(this.list, h("p", { class: "dim" }, "Asking the clerk to group the sources…"));
        try {
          const out = await this.api.tool("topic_propose", {});
          if (out.error) throw new Error(String(out.detail ?? out.error));
          await this.load(true);
          const n = (out.proposed ?? []).length;
          this.list.prepend(h("p", { class: "note" }, out.detail ? String(out.detail)
            : `${n} topic${n === 1 ? "" : "s"} proposed from ${out.considered} sources.` +
              ((out.refile ?? []).length ? ` ${out.refile.length} source(s) fit a topic you already have.` : "")));
        } catch (e) {
          clear(this.list, h("p", { class: "error" }, (e as Error).message));
        }
      } }, "Propose topics");
    const scan = h("button", { class: "ghost", title: "Scan recorded term usages for a term seen across several sources",
      onclick: async () => {
        clear(this.list, h("p", { class: "dim" }, "Scanning term usages…"));
        try {
          const out = await this.api.tool("concept_candidates", {});
          await this.load(true);
          const n = (out.staged ?? []).length;
          this.list.prepend(h("p", { class: "note" }, n ? `${n} new concept${n === 1 ? "" : "s"} staged.` : "Nothing new to stage."));
        } catch (e) {
          clear(this.list, h("p", { class: "error" }, (e as Error).message));
        }
      } }, "Scan for concepts");
    // AR-F10: a person adds a source here, not only through Chat - a reference (web page,
    // arXiv id, DOI, GitHub repo) or a file from this computer, fetched and staged at once.
    const addStatus = h("span", { role: "status", class: "dim" });
    const addRef = h("input", { type: "text", placeholder: "URL, arXiv id, DOI or GitHub repo",
      "aria-label": "Reference to add" }) as HTMLInputElement;
    // Made when needed and never placed in the page, so the composer's paperclip input stays
    // the page's only file input.
    const addFile = document.createElement("input");
    addFile.type = "file";
    const ingest = async (ref: string, label: string) => {
      addStatus.textContent = `Adding ${label}…`;
      try {
        const out = await this.api.tool("ingest", { ref });
        if (out.error) throw new Error(String(out.detail ?? out.refused ?? out.error));
        const failed = out.state === "failed" || out.status === "failed";
        // Already held is not a staging: say so, with where the held copy is (2026-12-03: four
        // different manifest.md files each reported "Staged manifest." and none was staged).
        const held = out.status === "already_held";
        addStatus.textContent = failed
          ? `Not added: ${out.reason ?? out.detail ?? "the fetch failed"} (Listed under Failed).`
          : held ? `Not added: ${out.name ?? label} is already held${out.path ? ` (${out.path})` : out.detail ? ` (${out.detail})` : ""}.`
          : `Staged ${out.name ?? label}.`;
        addRef.value = "";
        this.kind = "source";
        this.status = this.statuses.value = failed ? "failed" : "staged";
        paint();
        await this.load(true);
      } catch (e) { addStatus.textContent = `Not added: ${(e as Error).message}`; }
    };
    addFile.onchange = async () => {
      const file = addFile.files?.[0];
      addFile.value = "";
      if (!file) return;
      addStatus.textContent = `Uploading ${file.name}…`;
      try { const saved = await this.api.attach(file); await ingest(saved.path, saved.name); }
      catch (e) { addStatus.textContent = `Not added: ${(e as Error).message}`; }
    };
    addRef.addEventListener("input", () => { if (addStatus.textContent) addStatus.textContent = ""; });
    const addForm = h("form", { class: "add-source", hidden: true, "aria-label": "Add a source",
      onsubmit: (e: Event) => {
        e.preventDefault();
        const ref = addRef.value.trim();
        if (!ref) { addStatus.textContent = "Enter a URL, arXiv id, DOI, or GitHub repo first."; addRef.focus(); return; }
        void ingest(ref, ref);
      } },
      addRef, h("button", { type: "submit", class: "primary" }, "Fetch and stage"),
      h("button", { type: "button", class: "ghost", onclick: () => addFile.click() }, "Choose a file…"),
      addStatus);
    const add = h("button", { class: "ghost", title: "Add a source to Staging: a reference or a file",
      "aria-expanded": "false", onclick: () => {
        addForm.hidden = !addForm.hidden;
        add.setAttribute("aria-expanded", String(!addForm.hidden));
        if (!addForm.hidden) addRef.focus();
      } }, "Add source");
    paint();
    this.paintKinds = paint;
    this.evidenceMode.value = preference("evidence","beside");
    const layout = () => this.el.classList.toggle("lib-evidence-demand", this.evidenceMode.value === "demand");
    layout();
    this.evidenceMode.onchange = () => { remember("evidence",this.evidenceMode.value); layout();
      const evidence = this.detail.querySelector("details.lib-review-evidence") as HTMLDetailsElement | null;
      if (evidence) evidence.open = this.evidenceMode.value === "beside";
    };
    this.splitEl = h("div", { class: "split" }, this.list, this.detail);
    this.el.append(h("div", { class: "view-head" }, heading, kinds),
      intro,
      h("div", { class: "view-head review-toolbar" }, statuses, this.evidenceMode,
      h("button", { class: "ghost", onclick: () => void this.load(true) }, "Refresh"), scan, propose, add),
      addForm, this.banner, this.bulk,
      this.splitEl, this.folderHost, this.workBoard.el);
    this.bulk.hidden = true;
  }

  /** The bar over the list: how many are ticked, and what can be done with them. */
  private paintBulk(): void {
    const status = this.bulkStatusFilter;
    const on = this.kind === "source" && this.hasTickableItems && (APPROVABLE.includes(status) || DEFERRABLE.includes(status));
    this.bulk.hidden = !on;
    if (!on) return;
    const n = this.picked.size;
    this.bulkCount.textContent = n ? `${n} ticked` : "Tick sources to decide several at once";
    this.bulkApprove.textContent = `Approve ${n || ""} ticked`.replace("  ", " ");
    this.bulkDefer.textContent = `Defer ${n || ""} ticked`.replace("  ", " ");
    this.bulkApprove.hidden = !APPROVABLE.includes(status);
    this.bulkDefer.hidden = this.bulkReason.hidden = !DEFERRABLE.includes(status);
    for (const button of [this.bulkApprove, this.bulkDefer, this.bulkClear]) button.disabled = n === 0;
  }

  /** Send each ticked source on its own, with the revision its row showed; report each. */
  private async decideTicked(decision: "approve" | "defer"): Promise<void> {
    const ids = [...this.picked].filter(id => this.rows.has(id));
    if (!ids.length) return;
    const reason = this.bulkReason.value.trim();
    if (decision === "defer" && !reason) {
      this.bulkStatus.textContent = "A deferral needs its reason.";
      this.bulkReason.focus();
      return;
    }
    for (const button of [this.bulkApprove, this.bulkDefer, this.bulkClear]) button.disabled = true;
    this.bulkStatus.textContent = `Sending ${ids.length}…`;
    const done: string[] = [], changed: string[] = [], refused: string[] = [];
    for (const id of ids) {
      const row = this.rows.get(id) ?? {};
      const name = String(row.name || id);
      try {
        const out = await this.api.tool("staging_decide", { item_ids: [id], decision,
          ...(decision === "defer" ? { reason } : {}),
          ...(row.staged_revision ? { staged_revision: row.staged_revision } : {}) });
        const r = (out.results ?? [])[0] ?? out;
        if (out.refused === "DOCUMENT_ACTIVE") changed.push(name);
        else if (out.error || r.error || r.refused) {
          refused.push(`${name}: ${String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error)}`);
        } else done.push(name);
      } catch (e) {
        refused.push(`${name}: ${(e as Error).message}`);
      }
      // Decided or not, it is unticked: one that changed needs a fresh look first.
      this.picked.delete(id);
    }
    this.bulkStatus.textContent = "";
    if (decision === "defer" && !changed.length && !refused.length) this.bulkReason.value = "";
    await this.load();
    this.detailLocked = true;
    const verb = decision === "approve" ? "Approved" : "Deferred";
    clear(this.detail, h("div", { class: "bulk-outcome", role: "status" },
      h("p", { class: done.length ? "ok" : "dim" }, `${verb} ${done.length} of ${ids.length}.` +
        (decision === "approve" && done.length ? " They wait for the batch above: nothing is in the library yet." : "")),
      done.length ? h("ul", {}, done.map(name => h("li", {}, name))) : null,
      changed.length ? h("p", { class: "warn" }, `Changed since this list was shown, so left untouched: ${changed.join(", ")}. Open each to see what changed before deciding it.`) : null,
      refused.length ? h("p", { class: "error" }, "Not decided:") : null,
      refused.length ? h("ul", {}, refused.map(text => h("li", {}, text))) : null));
  }

  /** `reset`: an explicit visit (opening the view, Refresh, switching kind) —
   * always shows the placeholder when nothing is selected. Left false, an
   * automatic reload (another surface's decision arriving over the event
   * stream) refreshes the list without wiping a just-shown outcome message. */
  async load(reset = false): Promise<void> {
    this.restorePosition();
    this.workBoard.el.hidden = this.kind !== "work";
    this.el.querySelector<HTMLElement>(".lib-review-toolbar")!.hidden = this.kind === "work";
    this.banner.hidden = this.kind === "work";
    if (this.kind === "work") {
      ++this.listRequest; this.splitEl.hidden = true; this.folderHost.hidden = true; this.bulk.hidden = true;
      await this.workBoard.load(); return;
    }
    this.workBoard.dispose();
    const request = ++this.listRequest;
    if (reset) this.detailLocked = false;
    clear(this.list, h("p", { class: "dim" }, "Loading…"));
    this.bulkStatusFilter = this.kind === "source" ? this.status : "";
    this.hasTickableItems = false;
    this.paintBulk();
    if (this.kind === 'folder') {
      clear(this.detail);
      this.splitEl.hidden = true;
      this.folderHost.hidden = false;
      const folderHost = h('div');
      // The badge is the same "waiting" count the list below filters to.
      // staging_list counts every kind when kind is empty; "folder" is not a listed kind.
      const refreshCounts = () => {
        const countRequest = ++this.countsRequest;
        void this.api.tool("staging_list", { kind: "", status: "staged", limit: 1 })
          .then(counted => {
            if (!this.stopped && counted.counts && countRequest === this.countsRequest) {
              this.counts = counted.counts; this.paintKinds();
            }
          }).catch(() => {});
      };
      try {
        await folderReview(this.api, folderHost, '', refreshCounts);
        if (request === this.listRequest && this.kind === 'folder' && !this.stopped) clear(this.folderHost, folderHost);
      }
      catch (e) { if (request === this.listRequest) clear(this.folderHost, h('p', { class: 'error' }, (e as Error).message)); }
      return;
    }
    this.folderHost.hidden = true;
    this.splitEl.hidden = false;
    if (this.kind === "offering") return this.loadOfferings(request);
    try {
      const status = this.kind === "source" ? this.status : "staged";
      const countRequest = ++this.countsRequest;
      // The tool returns at most 50 rows a call, so the list is read a page at a time by offset
      // until it holds as many rows as are being shown (a reload keeps the length it had).
      let out = await this.api.tool("staging_list", { kind: this.kind, status, limit: Math.min(50, this.listLimit), offset: 0 });
      if (!out.error && out.counts && !this.stopped && countRequest === this.countsRequest) {
        this.counts = out.counts;
        this.paintKinds();
      }
      while (!out.error && (out.items ?? []).length < Math.min(this.listLimit, Number(out.total ?? 0))) {
        const have = (out.items ?? []).length;
        const more = await this.api.tool("staging_list", { kind: this.kind, status, limit: Math.min(50, this.listLimit - have), offset: have });
        if (more.error || !(more.items ?? []).length) break;
        out = { ...out, items: [...out.items, ...more.items], total: more.total ?? out.total };
        if (request !== this.listRequest || this.stopped) return;
      }
      if (request !== this.listRequest || this.stopped) return;
      if (out.error) throw new Error(String(out.detail ?? out.error));
      if (this.waitingOfferings === undefined || reset) {
        void this.api.get("/api/offerings/staged").then(data => {
          if (request !== this.listRequest || this.stopped || !Array.isArray(data.offerings)) return;
          this.waitingOfferings = data.offerings.filter((row: {status: string}) => row.status !== "declined").length;
          this.paintKinds();
        }).catch(() => {});
      }
      const items = (out.items ?? []) as any[];
      const total = Number(out.total ?? items.length);
      // Ticks belong to this list as shown: a source no longer in it is unticked.
      const canTick = (item: any) => !(item.ref && (item.status === "queued" || item.status === "failed"));
      this.rows = new Map(items.map(item => [String(item.id), item]));
      this.bulkStatusFilter = status;
      this.hasTickableItems = items.some(canTick);
      for (const id of [...this.picked]) {
        const rowItem = this.rows.get(id);
        if (!rowItem || !canTick(rowItem)) this.picked.delete(id);
      }
      const ticking = this.kind === "source" && this.hasTickableItems && (APPROVABLE.includes(status) || DEFERRABLE.includes(status));
      this.list.setAttribute("role", ticking ? "list" : "listbox");
      const row = (item: any, button: HTMLElement) => ticking && canTick(item)
        ? h("div", { class: "item-row", role: "listitem" },
            h("input", { type: "checkbox", "data-tick": item.id, checked: this.picked.has(String(item.id)),
              "aria-label": `Tick ${item.name || item.id}`, onchange: (event: Event) => {
                const box = event.target as HTMLInputElement;
                if (box.checked) this.picked.add(String(item.id)); else this.picked.delete(String(item.id));
                this.bulkStatus.textContent = "";
                this.paintBulk();
              } }), button)
        : button;
      this.paintBulk();
      clear(this.list,
        h("p", { class: "dim" }, `${out.total ?? items.length} ${status === "staged" ? "waiting" : status}`),
        items.length ? items.map((item) => row(item, h("button", {
          "data-item": item.id, class: `item${item.id === this.selected ? " sel" : ""}`,
          ...(ticking ? { "aria-current": item.id === this.selected ? "true" : undefined }
            : { role: "option", "aria-selected": String(item.id === this.selected) }),
          onclick: () => this.show(item.id),
        }, item.sensitivity === "review" ? h("span", { class: "flag", title: "sensitive: a person decides" }, "⚑ ") : null,
          item.name || item.id,
          h("small", {}, (item.kind === "lens"
            ? [item.source ? `from ${item.source}` : "", item.locator]
            : item.kind === "concept"
            ? [`${item.sources ?? 0} source${item.sources === 1 ? "" : "s"}`, `${item.usages ?? 0} usage${item.usages === 1 ? "" : "s"}`]
            : item.kind === "topic"
            ? [`${item.coverage?.sources ?? 0} of ${item.coverage?.of ?? 0} sources`, item.duplicate_of ? `close to ${item.duplicate_of}` : ""]
            : item.ref
            ? [item.failure ? `failed: ${item.failure.stage}` : "not yet fetched", item.note]
            : item.status === "enriched" || item.status === "partial"
            ? [item.topic, `coverage ${item.processing?.coverage ?? "?"}`]
            : item.status === "failed"
            ? [`failed at ${item.failure?.stage ?? "?"}`]
            : [item.topic, item.drafted ? "drafted" : item.reviewed ? "draft queued" : "no draft yet",
               item.deep_read ? `read ${item.deep_read}` : "", item.fit]).filter(Boolean).join(" · ")))))
          : h("p", { class: "dim" }, "Nothing here."),
        // The list is a page: say so, and let the rest be reached (the header counts them all).
        total > items.length ? h("p", { class: "note" }, `Showing ${items.length} of ${total}. `,
          h("button", { class: "ghost", type: "button", onclick: () => { this.listLimit += 50; void this.load(); } },
            "Show 50 more")) : null);
      await this.finishRestore(items.map(item => item.id));
      if (!this.selected && !this.detailLocked) {
        const emptyHint: Record<string, string> = {
          concept: "No staged concepts yet. Use “Scan for concepts” above to look for recurring terms across sources.",
          topic: "No proposed topics yet. Use “Propose topics” above to group the library's sources.",
          lens: "No lenses waiting for review. Deep-read a source to stage candidate lenses.",
          import: "No V1 notes waiting for review.",
          source: "No sources match this filter. Choose another filter above or click “Add source”.",
        };
        clear(this.detail, h("p", { class: "dim" },
          items.length ? "Choose an item to see its draft beside its evidence."
            : (emptyHint[this.kind] ?? "Nothing waiting here right now.")));
      }
    } catch (e) {
      clear(this.list, h("p", { class: "error" }, (e as Error).message));
    }
    void this.paintBanner();
  }

  /** Open one staged offering here (the chat's "Read the draft" on a promotion question). */
  focusOffering(id: string): void {
    this.kind = "offering";
    this.selected = id;
    this.pending = id;
    this.paintKinds();
  }

  /** Jump directly to a staged item from Search -> staging scope. */
  async focusItem(kind: string, id: string, status = ""): Promise<void> {
    if (kind === "offering") {
      this.focusOffering(id);
      await this.load(true);
      return;
    }
    const valid = ["source", "folder", "lens", "concept", "topic", "import"];
    if (valid.includes(kind)) this.kind = kind;
    if (this.kind === "source" && status && Array.from(this.statuses.options).some((o) => o.value === status)) {
      this.statuses.value = this.status = status;
    }
    this.selected = id;
    this.paintKinds();
    await this.load(true);
    if (id && this.kind !== "folder") await this.show(id);
  }

  /** Offering drafts wait in staging/offerings/ until promoted: listed here so a person
   * reads one before answering "promote it?" (Test Report A2 b). Not staging items -
   * each belongs to the session that drafted it, and its decision is recorded there. */
  private async loadOfferings(request: number): Promise<void> {
    try {
      const out = await this.api.get("/api/offerings/staged");
      if (request !== this.listRequest || this.stopped) return;
      const rows = (out.offerings ?? []) as any[];
      const waiting = rows.filter((r) => r.status !== "declined").length;
      this.waitingOfferings = waiting;
      this.paintKinds();
      clear(this.list,
        h("p", { class: "dim" }, `${waiting} waiting${rows.length > waiting ? ` · ${rows.length - waiting} declined` : ""}`),
        rows.length ? rows.map((r) => h("button", {
          "data-item": r.offering, class: `item${r.offering === this.selected ? " sel" : ""}`, role: "option",
          "aria-selected": String(r.offering === this.selected), onclick: () => void this.showOffering(r.offering),
        }, r.challenged ? h("span", { class: "flag", title: "a claim the review challenged was kept: yours to weigh" }, "⚑ ") : null,
          r.title,
          h("small", {}, [r.project || "Insights", `${r.claims} claim${r.claims === 1 ? "" : "s"}`,
            r.question ? "asked: promote?" : r.status === "declined" ? "declined" : "",
            r.session_status === "closed" ? "session closed" : ""].filter(Boolean).join(" · "))))
          : h("p", { class: "dim" }, "No offering waits to be promoted."));
      await this.finishRestore(rows.map(row => row.offering));
      if (this.pending) {
        const id = this.pending;
        this.pending = "";
        return this.showOffering(id);
      }
      if (!this.selected && !this.detailLocked) {
        clear(this.detail, h("p", { class: "dim" },
          rows.length ? "Choose an offering to read it before deciding." : "No offerings waiting right now."));
      }
    } catch (e) {
      clear(this.list, h("p", { class: "error" }, (e as Error).message));
    }
    void this.paintBanner();
  }

  private async showOffering(id: string): Promise<void> {
    this.selected = id;
    this.savePosition();
    this.detailLocked = false;
    this.list.querySelectorAll<HTMLElement>(sel(".item")).forEach(button => {
      const selected = button.dataset.item === id;
      button.classList.toggle(cls("sel"), selected);
      if (button.getAttribute("role") === "option") button.setAttribute("aria-selected", String(selected));
      else if (selected) button.setAttribute("aria-current", "true");
      else button.removeAttribute("aria-current");
    });
    clear(this.detail, h("p", { class: "dim" }, "Loading…"));
    let r: any;
    try {
      r = await this.api.get(`/api/offerings/staged?id=${encodeURIComponent(id)}`);
    } catch (e) {
      clear(this.detail, h("p", { class: "error" }, (e as Error).message));
      return;
    }
    if (this.selected !== id || this.stopped) return;
    const status = h("div", { role: "status" });
    const decide = (d: string) => async () => {
      try {
        const out = await this.api.post("/api/offerings/decide", { id, decision: d });
        if (out.error) throw new Error(String(out.detail ?? out.error));
        this.selected = "";
        await this.load();
        this.detailLocked = true;
        clear(this.detail, h("p", { class: "ok", role: "status" },
          out.resumed ? `${r.title}: answered - the session carries on and ${d === "promote" ? "promotes" : "declines"} it.`
            : out.promoted ? [`${r.title}: promoted to `, h("a", { href: "#", onclick: (e: Event) => {
                e.preventDefault(); this.openNote(String(out.promoted));
              } }, String(out.promoted)), out.findable === false ? " (not yet found by search)" : "", "."]
            : `${r.title}: declined. It stays here, and can still be promoted.`));
      } catch (e) {
        clear(status, h("p", { class: "error" }, (e as Error).message));
      }
    };
    const review = r.review ?? {};
    const reviewed = ["holds", "unchecked", "queued"].filter((k) => review[k]).map((k) => `${review[k]} ${k}`);
    clear(this.detail,
      h("div", { class: "view-head" }, h("strong", {}, r.title)),
      h("p", { class: "dim" }, [r.kind.replace(/_/g, " "), r.created, `for ${r.project || "Insights"}`,
        `${r.claims} claim${r.claims === 1 ? "" : "s"}, each quote found in its source`,
        reviewed.length ? `review: ${reviewed.join(", ")}${review.by ? ` (${review.by})` : ""}` : "",
        `session ${r.session} (${r.session_status})`].filter(Boolean).join(" · ")),
      r.challenged ? h("p", { class: "warn" }, `⚑ ${r.challenged} claim${r.challenged === 1 ? "" : "s"} the review challenged ${r.challenged === 1 ? "was" : "were"} kept by the agent, with its reason - read ${r.challenged === 1 ? "it" : "them"} before promoting.`) : null,
      h("p", { class: "note" }, r.question ? "The session has asked you to promote this. Your choice here answers it."
        : r.status === "declined" ? "You declined this. It stays in staging; promoting it now still moves it into the library."
        : "The session has not asked yet. Promoting moves it into the library now."),
      h("div", { class: "offering-body" }, render(String(r.text ?? ""), this.openNote, { frontmatter: true })),
      h("div", { class: "row2 tight" },
        h("button", { class: "primary", onclick: decide("promote") }, "Promote into the library"),
        r.status === "declined" ? null : h("button", { class: "ghost", onclick: decide("decline") }, "Decline")),
      status);
  }

  /** Approving a source only queues it: a person begins the batch here, and nothing
   * else starts it. The count is the approved set not yet
   * started; while a batch runs, later approvals are counted apart, for the next run. */
  async focusBatch(id: string): Promise<void> {
    await this.paintBanner();
    const button = this.banner.querySelector<HTMLButtonElement>(`[data-command="${id}"]`);
    if (button) { button.focus(); return; }
    this.banner.append(h("p", {class:"note"}, "This batch action is unavailable for the current queue."));
  }

  private async paintBanner(): Promise<void> {
    let b: any;
    try {
      b = await this.api.tool("batch_status", {});
    } catch {
      clear(this.banner);
      return;
    }
    if (this.stopped) return;
    const waiting = Number(b.waiting ?? 0);
    const running = b.status === "running";
    const start = (id: string, label: string, args: Record<string, unknown>, cls = "primary") =>
      h("button", { class: cls, "data-command": id, onclick: async (e: Event) => {
        const button = e.currentTarget as HTMLButtonElement; button.disabled = true;
        try {
          const out = await this.api.tool("process_approved", { ...args, background: true });
          if (out.error || out.refused) throw new Error(String(out.detail ?? out.refused ?? out.error));
        } catch (err) {
          this.banner.append(h("p", { class: "error" }, (err as Error).message));
          button.disabled = false; return;
        }
        this.onBatch("start");
        void this.paintBanner();
      } }, label);
    const rows: HTMLElement[] = [];
    if (running) {
      const cur = b.current ?? {};
      rows.push(h("div", { class: "row2 tight" },
        h("span", {}, h("strong", {}, `Processing ${b.processed ?? 0} of ${b.total ?? 0}`),
          cur.item ? ` · ${cur.item}: ${cur.stage}${cur.detail ? ` - ${cur.detail}` : ""}` : ""),
        h("button", { class: "ghost", "data-command": "stop", onclick: async (e: Event) => {
          const button = e.currentTarget as HTMLButtonElement; button.disabled = true;
          try {
            const result = await this.api.tool("batch_cancel", {});
            if (result.error || result.refused) throw Error(String(result.detail ?? result.error ?? result.refused));
            await this.paintBanner();
          } catch (err) { button.disabled = false; this.banner.append(h("p",{class:"error"},(err as Error).message)); }
        } }, "Stop after this stage")));
      if (waiting) rows.push(h("p", { class: "note inline" }, `${waiting} more approved, waiting for the next run.`));
    } else {
      const unfinished = (b.items ?? []).some((i: any) => i.status === "processing");
      if (b.status === "failed") {
        rows.push(h("p", { class: "error" },
          `Batch processing stopped: ${b.detail ?? "review the unfinished source before resuming"}.`));
      }
      if (unfinished && ["interrupted", "cancelled", "failed"].includes(b.status)) {
        rows.push(h("div", { class: "row2 tight" },
          h("span", {}, `The last batch stopped${b.detail ? ` (${b.detail})` : ""} with sources unfinished.`),
          start("resume", "Resume it", { resume: b.run }, "ghost")));
      }
      if (waiting) {
        rows.push(h("div", { class: "row2 tight" },
          h("strong", {}, waiting === 1 ? "1 source approved and awaiting ingestion."
            : `${waiting} sources approved and awaiting ingestion.`),
          start("approved", "Process approved sources", {})));
      }
      const onModel = Number(b.waiting_on_model ?? 0);
      if (onModel) {
        rows.push(h("div", { class: "row2 tight" },
          h("span", {}, `${onModel} source${onModel === 1 ? " has" : "s have"} reading steps that waited for a model. `
            + "With models chosen (",
            h("button", { class: "link", type: "button", onclick: () => this.openModels() }, "Choose models"),
            "), run just those steps:"),
          start("retry", "Run the waiting steps", { retry_waiting: true }, "ghost")));
      }
    }
    if (rows.length && !running) rows.push(h("small", {class:"note"}, this.routeHint() + " Estimated cost and total content sent are unknown before the run."));
    if (this.wasRunning && !running && b.status === "finished") this.onBatch("finish");
    clear(this.banner, rows.length ? h("div", { class: "warn" }, rows) : null);
    window.clearTimeout(this.poll);
    if (running) this.poll = window.setTimeout(() => void this.paintBanner(), 2000);
    else if (this.wasRunning && this.kind === "source") void this.load();   // it just finished
    this.wasRunning = running;
  }

  private decisionError(status: HTMLElement, id: string, error: unknown,
                        keep?: () => KeptDraft): void {
    // Keep the current form intact. Only an explicit reload refreshes it; do not
    // silently refresh tokens and re-submit an approval for changed text. A Source's
    // draft is carried over the reload (M1a), so a stale revision
    // costs the person a check, not their edits.
    clear(status, h("p", { class: "error" }, (error as Error).message),
      h("button", { class: "ghost", onclick: () => {
        if (keep) this.keptDrafts.set(id, keep());
        void this.show(id);
      } }, keep ? "Reload item, keeping your edits" : "Reload item (discards form edits)"));
  }

  private async show(id: string): Promise<void> {
    this.selected = id;
    this.savePosition();
    this.detailLocked = false;
    this.list.querySelectorAll<HTMLElement>(sel(".item")).forEach(button => {
      const selected = button.dataset.item === id;
      button.classList.toggle(cls("sel"), selected);
      if (button.getAttribute("role") === "option") button.setAttribute("aria-selected", String(selected));
      else if (selected) button.setAttribute("aria-current", "true");
      else button.removeAttribute("aria-current");
    });
    clear(this.detail, h("p", { class: "dim" }, "Loading…"));
    let item: any;
    try {
      item = await this.api.tool("staging_show", { item_id: id });
      if (item.error) throw new Error(String(item.detail ?? item.error));
    } catch (e) {
      clear(this.detail, h("p", { class: "error" }, (e as Error).message));
      return;
    }
    if (this.stopped || this.selected !== id) return;
    if (item.kind === "lens") return this.showLens(item);
    if (item.kind === "concept") return this.showConcept(item);
    if (item.kind === "topic") return this.showTopic(item);
    if (item.kind === "import") return this.showImport(item);
    if (item.ref && (item.status === "queued" || item.status === "failed")) return this.showQueued(item);
    const draft = item.review?.draft ?? {};
    const draftNeedsReview = ["not_confident", "needs_review"].includes(draft.status);
    const bottom = h("textarea", { class: "f", id: "lib-bl", placeholder: "One or two sentences: what this is, from the evidence." }) as HTMLTextAreaElement;
    bottom.value = draft.bottom_line ?? "";
    const solves = h("textarea", { class: "f short", id: "lib-solves", placeholder: "What problem it solves, for whom." }) as HTMLTextAreaElement;
    solves.value = draft.what_it_solves ?? "";
    const reason = h("input", { type: "text", placeholder: "Reason (for a rejection or deferral)", "aria-label": "Reason" }) as HTMLInputElement;
    const status = h("div", { role: "status" });
    const kept = this.keptDrafts.get(id);
    if (kept) {
      this.keptDrafts.delete(id);
      bottom.value = kept.bottom_line; solves.value = kept.what_it_solves; reason.value = kept.reason;
      status.append(h("p", { class: "note" },
        "Your edits were kept over the reloaded item. Check them against what changed, then decide again."));
    }
    const keep = (): KeptDraft => ({ bottom_line: bottom.value, what_it_solves: solves.value, reason: reason.value });
    const isModel = item.source_kind === "model";
    const bestFor = new Set<string>((item.fields?.best_for ?? []) as string[]);
    let suggestedTier = (item.fields?.suggested_tier ?? "") as string;
    const bestForButtons = BEST_FOR_TAGS.map((tag) => {
      const btn = h("button", { type: "button", "aria-pressed": String(bestFor.has(tag)),
        onclick: () => {
          if (bestFor.has(tag)) bestFor.delete(tag); else bestFor.add(tag);
          btn.setAttribute("aria-pressed", String(bestFor.has(tag)));
        } }, untag(tag)) as HTMLButtonElement;
      return btn;
    });
    const tierButtons: HTMLButtonElement[] = TIERS.map((t) => h("button", {
      type: "button", "aria-pressed": String(suggestedTier === t),
      onclick: () => {
        suggestedTier = t;
        tierButtons.forEach((b, i) => b.setAttribute("aria-pressed", String(TIERS[i] === t)));
      } }, untag(t)) as HTMLButtonElement);
    const decide = (decision: string) => async () => {
      try {
        const out = await this.api.tool("staging_decide", { item_ids: [id], decision, reason: reason.value,
          ...(item.revision ? { revision: item.revision } : {}),
          ...(item.staged_revision ? { staged_revision: item.staged_revision } : {}),
          bottom_line: bottom.value, what_it_solves: solves.value,
          ...(isModel ? { fields: {
            ...(!item.promotion_progress || item.fields?.best_for !== undefined || bestFor.size
              ? { best_for: Array.from(bestFor) } : {}),
            ...(suggestedTier ? { suggested_tier: suggestedTier } : {}) } } : {}) });
        const r = (out.results ?? [])[0] ?? out;
        if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error));
        const outcome = decision === "accept"
          ? (r.merged_into ? `Merged ${(r.sections ?? []).join(", ") || "its sections"} into ${r.merged_into}; the previous text is kept on this item.`
            : r.promotion && !r.promotion.catalogued ? `Accepted: ${r.promotion.status}.` : `Accepted into the library and catalogued (coverage: ${r.coverage ?? "unknown"}).`) +
            (r.handoff ? " It joins your session as an undecided candidate." : "")
            + (r.originals_retained?.length ? " Attachments were copied; originals remain in place." : "")
            + (r.handoff_warning ? " Session handoff was not recorded; the library decision remains saved. Review the original session." : "")
          : decision === "approve" ? "Approved for ingestion: it waits for the batch above. Nothing is in the library yet."
          : decision === "reject" ? "Rejected." : "Deferred.";
        this.selected = "";
        if (r.session && r.session.session === this.currentSession()) this.onSessionUpdate(r.session);
        await this.load();                                   // the list, without it
        this.detailLocked = true;
        clear(this.detail, h("p", { class: "ok", role: "status" }, `${item.name}: ${outcome}`),
          (r.embedding_warnings ?? []).map((w: {stage:string; error:string; next:string}) =>
            h("p", {class:"warn"}, `Derived embeddings · ${w.stage}: ${w.error}. ${w.next}`)));
      } catch (e) {
        this.decisionError(status, id, e, keep);
      }
    };
    const draftIt = async () => {
      clear(status, h("p", { class: "dim" }, "Asking the clerk for an unframed draft…"));
      try {
        const out = await this.api.tool("staging_review", { item_id: id });
        if (out.error) throw new Error(String(out.detail ?? out.error));
        // Queued or not, the review wrote to the item, so show it again: the page would otherwise
        // keep the revision from before and the next Accept would fail as a stale write.
        await this.show(id);
        if (out.draft?.status === "queued") {
          const why = out.draft.reason ? String(out.draft.reason) : "no clerk model is available";
          this.detail.prepend(h("p", { class: "warn", role: "status" },
            `Queued: the clerk could not run (${why}). ` +
            (why.includes("experimental") ? 
              "You're using an experimental clerk route - this reminder will disappear once qualified. " :
              "Choose or qualify a Small tasks model in Settings → Models & services, or run the clerk agent. "),
            h("button", { class: "ghost", onclick: () => this.openModels() }, "Qualify clerk now")));
        }
      } catch (e) {
        clear(status, h("p", { class: "error" }, (e as Error).message));
      }
    };
    const readIt = async () => {
      clear(status, h("p", { class: "dim" }, "Reading the whole text, part by part…"));
      try {
        const out = await this.api.tool("deep_read", { item_id: id });
        if (out.error) throw new Error(String(out.detail ?? out.error));
        await this.show(id);
        const lensNote = out.lenses_staged?.length
          ? ` ${out.lenses_staged.length} lens${out.lenses_staged.length === 1 ? "" : "es"} staged for review under Lenses.` : "";
        const waitNote = out.waiting_on_clerk
          ? ` ${out.waiting_on_clerk} part${out.waiting_on_clerk === 1 ? "" : "s"} waiting on a clerk model.` : "";
        this.detail.querySelector("[role=status]")?.replaceChildren(h("p", { class: "ok" },
          `Read ${out.read} of ${out.chunks} parts.${lensNote}${waitNote}`));
        void this.load();
      } catch (e) {
        clear(status, h("p", { class: "error" }, (e as Error).message));
      }
    };
    const dr = item.deep_read;
    const readCount = dr ? Object.keys(dr.read ?? {}).length : 0;
    // MF-013: a record without part fingerprints (version 2) kept only a count, so it cannot
    // show which text it read. Say so rather than present it as progress.
    const readLine = !dr
      ? "Only the opening of this source has been read."
      : dr.version !== 2
      ? "Deep read: earlier progress recorded only how many parts were read, not which text, so it is stale. Deep read again to read the text as it is now."
      : `Deep read: ${readCount} of ${dr.chunks} parts read${dr.lenses?.length ? `, ${dr.lenses.length} lens${dr.lenses.length === 1 ? "" : "es"} staged` : ""}.`;
    const sections = Object.entries((item.sections ?? {}) as Record<string, string>).filter(([, t]) => t);
    const queued = (item.review?.queued ?? []) as string[];
    const missing = (item.readiness ?? []) as string[];
    // Two approvals, never one "Accept" for both: approving spends
    // processing on it; accepting publishes it. "Accept as captured" is the deliberate
    // quick path: nothing further is read, and the note records `coverage: captured`.
    const st = String(item.status ?? "staged");
    const btn = (label: string, d: string, cls = "ghost", title = "") =>
      h("button", { class: cls, onclick: decide(d), ...(title ? { title } : {}) }, label);
    const proc = item.processing ?? {};
    const interrupted = item.promotion_progress && !item.promotion_progress.completed_at;
    const buttons = st === "accepted"
      ? [
          h("button", { class: "primary", onclick: () => this.openNote(item.accepted_to) }, "Open in Obsidian"),
          h("button", { class: "ghost", onclick: () => this.findInSearch(String(item.name ?? "")) }, "Find in Search"),
        ]
      : interrupted
      ? [btn("Finish acceptance", "accept", "primary"), btn("Reject", "reject"), btn("Defer", "defer")]
      : item.revision_of
      ? [btn("Accept", "accept", "primary"), btn("Reject", "reject"), btn("Defer", "defer")]
      : st === "enriched"
      ? [btn("Accept into library", "accept", "primary"), btn("Reject", "reject"), btn("Defer", "defer")]
      : st === "partial"
      ? [btn("Approve for ingestion again", "approve", "primary", "Runs only the unfinished stages; finished ones are kept"),
         btn("Accept with partial coverage", "accept", "ghost", "The note records its coverage and what was not examined"),
         btn("Reject", "reject"), btn("Defer", "defer")]
      : st === "approved"
      ? [btn("Reject", "reject"), btn("Defer", "defer", "ghost", "Take it out of the waiting batch")]
      : st === "processing" || st === "queued"
      ? []
      : st === "failed"
      ? [btn("Approve for ingestion again", "approve", "primary"), btn("Reject", "reject")]
      : st === "staged" || st === "deferred"
      ? [btn("Approve for ingestion", "approve", "primary", "Read it in full and review it in the next batch, then accept it"),
         btn("Reject", "reject"), btn("Defer", "defer"),
         btn("Accept as captured", "accept", "ghost", "Catalogue it now from what capture read, without ingesting it; the note records coverage: captured")]
      : [];
    const stage = st === "accepted"
      ? h("p", { class: "note" }, `Accepted into the library (coverage: ${item.coverage ?? proc.coverage ?? "unknown"}).`)
      : st === "approved"
      ? h("p", { class: "note" }, "Approved for ingestion: it waits for the batch (the banner above). Nothing is in the library yet.")
      : st === "processing" ? h("p", { class: "note" }, `Being ingested in ${item.batch ?? "a batch"}.`)
      : st === "enriched" || st === "partial" ? h("div", {},
          h("p", { class: "note" }, st === "enriched"
            ? `Ingested in ${proc.run ?? "a batch"}: every stage complete, coverage ${proc.coverage ?? "unknown"}.`
            : `Ingested in ${proc.run ?? "a batch"} with gaps: coverage ${proc.coverage ?? "unknown"}. Approve it again to run only what is unfinished, or accept it as it is - its note will say what was not examined.`),
          (proc.not_examined ?? []).length ? h("p", { class: "warn" }, `Not examined: ${(proc.not_examined as string[]).join("; ")}.`) : null)
      : st === "staged" || st === "deferred" ? h("p", { class: "note" }, "Captured: only what intake fetched has been read.")
      : st === "failed" && item.failure ? h("p", { class: "warn" }, `Ingestion failed at ${item.failure.stage}: ${item.failure.reason}`)
      : null;
    // The stage ledger and what capture found (R12): each stage's outcome, the quality
    // verdict with its next step, a possible duplicate, and the fit screen kept apart
    // from the neutral description.
    const intakeInfo = item.intake ?? {};
    const q = intakeInfo.quality ?? {};
    const ledger = (stages: Record<string, string>) =>
      Object.entries(stages ?? {}).map(([k, v]) => `${k}: ${v}`).join(" · ");
    const capture = h("div", {},
      Object.keys(intakeInfo.stages ?? {}).length ? h("p", { class: "dim" }, `Capture — ${ledger(intakeInfo.stages)}`) : null,
      Object.keys(proc.stages ?? {}).length ? h("p", { class: "dim" }, `Batch — ${ledger(proc.stages)}`) : null,
      // What capture found stays true, but its "Next:" is advice for a source the batch has not
      // yet run on. Once every batch stage is complete the step has happened.
      q.verdict && q.verdict !== "usable"
        ? (Object.keys(proc.stages ?? {}).length && Object.values(proc.stages as Record<string, string>).every(v => v === "complete")
          ? h("p", { class: "note" }, `At capture: ${q.reason}. The batch has since run.`)
          : h("p", { class: "warn" }, `${q.reason}. Next: ${q.next}.`))
        : null,
      item.possible_duplicate_of ? h("p", { class: "warn" }, `Possibly the same work as ${item.possible_duplicate_of}.`) : null,
      item.fit_screen ? h("p", { class: "note" }, `Screened against ${item.found_for?.brief ?? "its brief"}: `,
        h("strong", {}, String(item.fit_screen.verdict ?? item.fit_screen.status ?? "")),
        item.fit_screen.reason ? ` — ${item.fit_screen.reason}` : "", " (a fit judgement, kept apart from the description)") : null);
    clear(this.detail,
      h("div", { class: "view-head" }, h("strong", {}, item.name),
        item.canonical_url ? h("a", { href: item.canonical_url, target: "_blank", rel: "noreferrer noopener" }, "source ↗") : null),
      item.sensitivity === "review" ? h("p", { class: "warn" }, "⚑ Marked sensitive: only a person accepts it, and only a person clears the mark.") : null,
      stage,
      st === "staged" && !item.revision_of ? h("p", {class:"note"}, "Approve for ingestion queues a full read. Accept as captured publishes the current material with its limited coverage.") : null,
      interrupted ? h("div", { class: "warn", role: "note" },
        h("p", {}, "Acceptance was interrupted. Review the completed work before finishing with the same approved content. Changed content needs a source revision, not an overwrite."),
        h("p", {}, `Completed paths: ${(item.promotion_progress.completed_paths ?? []).join(", ") || "inspect the operation log"}.`),
        item.promotion_progress.source?.path ? h("a", { class: "wl", href: "#", onclick: (e: Event) => {
          e.preventDefault(); this.openNote(item.promotion_progress.source.path);
        } }, item.promotion_progress.source.path) : null,
        h("p", {}, "Original attachments remain in place. Rejecting or deferring does not undo completed copies or notes.")) : null,
      !item.revision_of && (item.file || item.clean_file) ? h("p", { class: "note" },
        "Accepting this source copies attachments to managed Sources files; original project files stay in place.") : null,
      capture,
      this.labelControl(item),
      item.revision_of ? h("p", { class: "note" }, "A revision of an accepted note, ",
        h("a", { class: "wl", href: "#", onclick: (e: Event) => { e.preventDefault(); this.openNote(item.revision_of); } }, item.revision_of),
        item.revision_kind === "dik"
          ? `: its Data and Information records rebuilt. Accepting adds ${Object.keys(item.sections ?? {}).join(", ")} to that note, each labelled with where its claims come from; the note's own prose is untouched (the previous text is kept on this item). Rejecting leaves the note as it is.`
          : ": its whole text read. Accepting merges its Claims and Evidence & Limits into that note (the previous text is kept on this item); rejecting leaves the note as it is.") : null,
      queued.length ? h("p", { class: "warn" },
        `⏳ Waiting on a clerk model for: ${queued.join(", ")}. Choose a tier 3 model under Model, `,
        h("button", {class:"ghost",onclick:this.openModels},"Configure reviewer model")) : null,
      (item.intake_notes ?? []).length ? h("p", { class: "note" }, `Intake could not read everything: ${(item.intake_notes as string[]).join("; ")}.`) : null,
      missing.length ? h("p", { class: "warn" }, `Still missing before this is catalogued fully: ${missing.join(", ")}.`) : null,
      h("div", { class: "columns" },
        h("div", {},
          h("label", { class: "f", for: "lib-bl" }, interrupted ? "Bottom Line (previously approved; review it)"
            : draft.bottom_line ? `Bottom Line (drafted by ${draft.model || "the clerk"}; edit it)` : "Bottom Line"),
          // ACCEPT-02, 2026-11-19: a draft the clerk was not confident in is kept, not hidden; a
          // person confirms or rewrites it before it is accepted.
          draftNeedsReview && draft.bottom_line
            ? h("p", { class: "warn" }, "Check this draft and its conditions against the evidence before accepting.")
            : null,
          bottom,
          h("label", { class: "f", for: "lib-solves" }, "What it solves"), solves,
          draft.bottom_line_quote || draft.what_it_solves_quote
            ? h("details", {class:"review-evidence", open:draftNeedsReview},
                h("summary", {}, "Excerpts used by the Clerk"),
                draft.bottom_line_quote ? h("blockquote", {}, draft.bottom_line_quote) : null,
                draft.what_it_solves_quote && draft.what_it_solves_quote !== draft.bottom_line_quote
                  ? h("blockquote", {}, draft.what_it_solves_quote) : null)
            : null,
          isModel ? h("div", {},
            h("label", { class: "f" }, "Best for (a clerk's first guess; confirm or correct it)"),
            h("div", { class: "seg", role: "group", "aria-label": "Best for" }, bestForButtons),
            h("label", { class: "f" }, "Suggested tier (a first guess)"),
            h("div", { class: "seg", role: "group", "aria-label": "Suggested tier" }, tierButtons)) : null,
          (draft.dropped ?? []).length ? h("p", { class: "note" }, `Draft checks: ${(draft.dropped as string[]).join("; ")}`) : null,
          reason,
          h("div", { class: "row2" }, buttons,
            st === "processing" || interrupted ? null
              : h("button", { class: "ghost push", onclick: draftIt }, draft.bottom_line ? "Redraft" : "Draft with the clerk")),
          h("div", { class: "row2" },
            h("span", { class: "note inline" }, readLine),
            st !== "processing" && !interrupted && (!dr || readCount < dr.chunks)
              ? h("button", { class: "ghost", onclick: readIt, title: "Claims and limits from every part, with pages; terms; and any reasoning stance the text teaches, staged as a lens" },
                  dr ? "Continue deep read" : "Deep read")
              : null),
          status),
        h("details", {class:"review-evidence", open:this.evidenceMode.value === "beside"}, h("summary", {}, "View source evidence"),
          sections.length ? h("label", { class: "f" }, "What was read") : null,
          sections.length ? h("div", { class: "sections" }, sections.map(([heading, body]) =>
            h("section", {}, h("h4", {}, heading), render(body, this.openNote)))) : null,
          h("label", { class: "f" }, "Evidence"),
          h("pre", { class: "evidence" }, String(item.evidence_text ?? "")))));
  }

  private showLens(item: any): void {
    const p = { ...(item.proposal ?? {}), ...item };
    // B1: every field says where it came from - the source's own words, or
    // drafted (by the extraction model or a pack's author), or reworded by
    // you - so a drafted probe is never read as something the source said.
    const origin: Record<string, string> = p.provenance ?? {};
    const ORIGIN_LABEL: Record<string, string> = {
      source: "from the source", model: "drafted by the model", pack: "written by the pack's author",
      person: "edited by you", "model+source": "drafted by the model, each with a source quote",
      "pack+source": "written by the pack's author, each with a source quote" };
    const head = (label: string, field: string) => h("h4", {}, label,
      origin[field] ? h("span", { class: `origin origin-${origin[field].replace("+", "-")}` }, ORIGIN_LABEL[origin[field]] ?? origin[field]) : null);
    const list = (label: string, items: unknown, field = "") => (items as string[] | undefined)?.length
      ? h("div", {}, head(label, field), h("ul", {}, (items as string[]).map((t) => h("li", {}, t)))) : null;
    // attends_to and probes carry their own grounding quote (E2) - shown
    // beside the claim, not behind a link (E9), so accepting means seeing
    // the evidence, not trusting the label.
    // C4: a probe another part of the text answers says so, with that claim.
    const groundedList = (label: string, items: { what?: string; question?: string; because?: string;
                                                  confirmed_by?: { claim: string; locator?: string } }[] | undefined, field = "") =>
      items?.length
        ? h("div", {}, head(label, field), h("ul", {}, items.map((it) =>
            h("li", {}, it.what ?? it.question ?? "", it.because ? h("blockquote", { class: "lens-quote small" }, it.because) : null,
              it.confirmed_by ? h("p", { class: "note" }, "Answered elsewhere in the text: ", it.confirmed_by.claim,
                it.confirmed_by.locator ? ` (${it.confirmed_by.locator})` : "") : null))))
        : null;
    const quotes: { quote: string; locator?: string; before?: string; after?: string }[] = p.quotes?.length ? p.quotes
      : (p.source_quote ? [{ quote: p.source_quote, locator: p.locator }] : []);
    // B2: each quote inside the passage it came from, so the stance is checked
    // against its context rather than a lifted sentence.
    const inContext = (q: { quote: string; locator?: string; before?: string; after?: string }) =>
      h("blockquote", { class: "lens-quote" },
        q.before ? h("span", { class: "quote-context" }, `…${q.before}`) : null,
        h("mark", {}, q.quote),
        q.after ? h("span", { class: "quote-context" }, `${q.after}…`) : null,
        q.locator ? h("cite", {}, ` — ${q.locator}`) : null);
    const trace = Object.entries((p.trace ?? {}) as Record<string, string>);
    const reason = h("input", { type: "text", placeholder: "Reason (for a rejection or deferral)",
      "aria-label": "Reason" }) as HTMLInputElement;
    const status = h("div", { role: "status" });
    // A person may reword the stance and say when it applies before accepting
    // (lenses.EDITABLE); the quotes are the source's, so they are not editable.
    // Only a changed field is sent, and the store keeps the original beside it.
    const editable: [string, string, boolean][] = [["name", "Name", false], ["catches", "The failure it catches", true],
      ["applies_when", "Applies when", true], ["not_when", "Not when", true],
      ["prompt_fragment", "The instruction a model would adopt", true],
      ["materials", "Material tags (comma-separated: paper, repository…)", false],
      ["tasks", "Task tags (comma-separated: assess, design, debug…)", false]];
    const initial = (key: string) => Array.isArray(p[key]) ? (p[key] as string[]).join(", ") : String(p[key] ?? "");
    const inputs = editable.map(([key, label, long]) => {
      const el = (long ? h("textarea", { class: "f", rows: key === "prompt_fragment" ? 4 : 2 })
        : h("input", { type: "text", class: "f" })) as HTMLInputElement | HTMLTextAreaElement;
      el.value = initial(key);
      el.id = `lens-edit-${key}`;
      return { key, el, row: h("div", {}, h("label", { class: "f", for: el.id }, label), el) };
    });
    const edits = () => Object.fromEntries(inputs.filter((i) => i.el.value.trim() !== initial(i.key).trim())
      .map((i) => [i.key, i.el.value.trim()]));
    const decide = (d: string) => async () => {
      try {
        const changed = d === "accept" ? edits() : {};
        const out = await this.api.tool("staging_decide", { item_ids: [item.id], decision: d, reason: reason.value,
          ...(item.staged_revision ? { staged_revision: item.staged_revision } : {}),
          ...(Object.keys(changed).length ? { fields: changed } : {}) });
        const r = (out.results ?? [])[0] ?? out;
        if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error));
        this.selected = "";
        await this.load();
        this.detailLocked = true;
        clear(this.detail, h("p", { class: "ok", role: "status" },
          `${p.name}: ${d === "accept" ? "accepted into the lens store" : d === "reject" ? "rejected" : "deferred"}.`));
      } catch (e) {
        this.decisionError(status, item.id, e);
      }
    };
    const source = p.source
      ? h("a", { class: "wl", href: "#", onclick: (e: Event) => { e.preventDefault(); this.openNote(p.source); } }, p.source)
      : "an unknown source";
    clear(this.detail,
      h("div", { class: "view-head" }, h("strong", {}, p.name ?? item.id)),
      h("p", {}, "A reasoning stance drawn from ", source,
        quotes.length > 1 ? ` (${quotes.length} passages)` : (p.locator ? ` (${p.locator})` : ""), "."),
      p.level === "document" ? h("div", { class: "note" },
        h("p", {}, "Drawn from the whole text, not one passage: it rests on these claims from different parts."),
        h("ul", {}, ((p.rests_on ?? []) as string[]).map((r) => h("li", {}, r)))) : null,
      origin.quotes ? h("p", { class: "dim small" },
        quotes.length === 1 ? "Source passage" : "Source passages",
        h("span", { class: "origin origin-source" }, "from the source"),
        " — highlighted within surrounding context.") : null,
      ...quotes.map(inContext),
      p.topic_warning ? h("p", { class: "note err" }, "No situation outside the source's own subject survived as a transfer: this may be a topic rather than a reusable stance.") : null,
      p.challenge?.verdict ? h("p", { class: "note", title: p.challenge.reason ? String(p.challenge.reason) : undefined },
        p.challenge.verdict === "holds" ? "Validation passed: stance grounded in the source"
          : p.challenge.verdict === "fails" ? `Validation flagged${p.challenge.reason ? `: ${p.challenge.reason}` : ""}`
          : `Validation: ${p.challenge.verdict}${p.challenge.reason ? ` — ${p.challenge.reason}` : ""}`) : null,
      p.resembles ? h("p", { class: "note" }, `Resembles a lens you already accepted: ${p.resembles.name}. Reject this one if it adds nothing.`) : null,
      p.perspective ? h("div", {}, head("The stance", "perspective"), h("p", {}, p.perspective)) : null,
      groundedList("Weighs", p.attends_to, "attends_to"),
      list("Lets fade", p.deprioritizes, "deprioritizes"),
      p.role_purpose ? h("div", {}, head("As a role", "role_purpose"), h("p", {}, p.role_purpose)) : null,
      list("Brings", p.role_capabilities, "role_capabilities"),
      list("Expected of it", p.role_expectations, "role_expectations"),
      list("Also fits", p.transfers_to, "transfers_to"),
      groundedList("Ask this of a similar artifact", p.probes, "probes"),
      p.catches ? h("div", {}, head("The failure this catches", "catches"), h("p", {}, p.catches)) : null,
      (p.applies_when || p.not_when) ? h("div", {}, head("When to reach for it", p.applies_when ? "applies_when" : "not_when"),
        p.applies_when ? h("p", {}, "Applies when: ", p.applies_when) : null,
        p.not_when ? h("p", {}, "Not when: ", p.not_when) : null) : null,
      p.prompt_fragment ? h("div", {}, head("The instruction a model would adopt", "prompt_fragment"),
        h("blockquote", { class: "lens-instruction" }, p.prompt_fragment)) : null,
      trace.length ? h("details", {}, h("summary", {}, "How this was drafted"),
        h("ul", {}, trace.map(([step, model]) => h("li", {}, `${step}: `, h("code", {}, model || "unknown model"))))) : null,
      h("p", { class: "note" }, "Check the stance is really in the quoted passage(s) before accepting it."),
      h("details", {}, h("summary", {}, "Edit before accepting"), inputs.map((i) => i.row)),
      reason,
      h("div", { class: "row2" },
        h("button", { class: "primary", onclick: decide("accept") }, "Accept"),
        h("button", { class: "ghost", onclick: decide("reject") }, "Reject"),
        h("button", { class: "ghost", onclick: decide("defer") }, "Defer")),
      status,
      h("details", {}, h("summary", {}, "The raw proposal"),
        h("pre", { class: "evidence" }, JSON.stringify(item.proposal ?? item, null, 1))));
  }

  private showConcept(item: any): void {
    const usages = (item.usages ?? []) as { source: string; sentence: string }[];
    const sources = (item.sources ?? []) as string[];
    const definition = h("textarea", { class: "f", id: "lib-def",
      placeholder: "In your own words: what this term or pattern means. Never drafted for you." }) as HTMLTextAreaElement;
    const kindSel = h("select", { "aria-label": "Concept kind" },
      h("option", { value: "term" }, "term"), h("option", { value: "pattern" }, "pattern")) as HTMLSelectElement;
    const imported = item.imported as { definition?: string; concept_kind?: string; aliases?: string[]; related?: string[] } | undefined;
    const aliases = h("input", { type: "text", placeholder: "Aliases, comma-separated (optional)",
      "aria-label": "Aliases" }) as HTMLInputElement;
    const related = h("input", { type: "text", placeholder: "Related concepts, comma-separated (optional)",
      "aria-label": "Related" }) as HTMLInputElement;
    const reason = h("input", { type: "text", placeholder: "Reason (for a rejection or deferral)",
      "aria-label": "Reason" }) as HTMLInputElement;
    const status = h("div", { role: "status" });
    const split = (v: string) => v.split(",").map((s) => s.trim()).filter(Boolean);
    if (imported) {
      // From V1: its own definition, offered to keep or reword - accepting is still a person's.
      definition.value = imported.definition ?? "";
      kindSel.value = imported.concept_kind ?? "term";
      aliases.value = (imported.aliases ?? []).join(", ");
      related.value = (imported.related ?? []).join(", ");
    }
    const decide = (d: string) => async () => {
      if (d === "accept" && !definition.value.trim()) {
        clear(status, h("p", { class: "error" }, "A Definition, in your own words, is needed to accept a concept."));
        return;
      }
      try {
        const out = await this.api.tool("staging_decide", { item_ids: [item.id], decision: d, reason: reason.value,
          ...(item.staged_revision ? { staged_revision: item.staged_revision } : {}),
          ...(d === "accept" ? { fields: { definition: definition.value, concept_kind: kindSel.value,
            aliases: split(aliases.value), related: split(related.value) } } : {}) });
        const r = (out.results ?? [])[0] ?? out;
        if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error));
        this.selected = "";
        await this.load();
        this.detailLocked = true;
        clear(this.detail, h("p", { class: "ok", role: "status" },
          `${item.name}: ${d === "accept" ? "accepted as a Concept note" : d === "reject" ? "rejected" : "deferred"}.`));
      } catch (e) {
        this.decisionError(status, item.id, e);
      }
    };
    clear(this.detail,
      h("div", { class: "view-head" }, h("strong", {}, item.name ?? item.id)),
      h("p", {}, `Seen across ${sources.length} source${sources.length === 1 ? "" : "s"}: `,
        sources.flatMap((s, i) => [i ? ", " : "", h("a", { class: "wl", href: "#",
          onclick: (e: Event) => { e.preventDefault(); this.openNote(s); } }, s)])),
      h("h4", {}, "Usages"),
      h("ul", {}, usages.map((u) => h("li", {}, h("blockquote", { class: "lens-quote small" }, u.sentence),
        h("cite", {}, ` — ${u.source}`)))),
      h("p", { class: "note" }, "Nothing above is drafted: the Definition below is your own words, "
        + "the one part of a concept note this catalogue never writes for you."),
      h("label", { class: "f", for: "lib-def" }, "Definition"), definition,
      h("label", { class: "f" }, "Kind"), kindSel,
      aliases, related, reason,
      h("div", { class: "row2" },
        h("button", { class: "primary", onclick: decide("accept") }, "Accept"),
        h("button", { class: "ghost", onclick: decide("reject") }, "Reject"),
        h("button", { class: "ghost", onclick: decide("defer") }, "Defer")),
      status);
  }

  /** A proposed topic, as the library's own sources suggest it (R8). It is reviewed here;
   * accepting, renaming or merging it into the taxonomy is done in Settings → Topics & organisation. */
  /** V1's Applications and branch offerings: the note as V1 wrote it, into its V2 folder. */
  private showImport(item: any): void {
    const reason = h("input", { type: "text", placeholder: "Reason (for a rejection or deferral)",
      "aria-label": "Reason" }) as HTMLInputElement;
    const status = h("div", { role: "status" });
    const decide = (d: string) => async () => {
      try {
        const out = await this.api.tool("staging_decide", { item_ids: [item.id], decision: d, reason: reason.value,
          ...(item.staged_revision ? { staged_revision: item.staged_revision } : {}) });
        const r = (out.results ?? [])[0] ?? out;
        if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error));
        this.selected = "";
        await this.load();
        this.detailLocked = true;
        clear(this.detail, h("p", { class: "ok", role: "status" },
          `${item.name}: ${d === "accept" ? `written to ${item.target}` : d === "reject" ? "rejected" : "deferred"}.`));
      } catch (e) {
        this.decisionError(status, item.id, e);
      }
    };
    clear(this.detail,
      h("div", { class: "view-head" }, h("strong", {}, item.name ?? item.id)),
      h("p", { class: "dim" }, `From V1 ${item.imported_from?.path ?? ""} - accepting writes it to ${item.target}, as V1 wrote it. V1's whole note is also kept as evidence.`),
      h("pre", { class: "import-body" }, String(item.body ?? "").slice(0, 4000)),
      reason,
      h("div", { class: "row2 tight" },
        h("button", { class: "primary", onclick: decide("accept") }, "Accept"),
        h("button", { class: "ghost", onclick: decide("defer") }, "Defer"),
        h("button", { class: "ghost", onclick: decide("reject") }, "Reject")),
      status);
  }

  private showTopic(item: any): void {
    const reason = h("input", { type: "text", placeholder: "Reason (for a rejection or deferral)",
      "aria-label": "Reason" }) as HTMLInputElement;
    const status = h("div", { role: "status" });
    const decide = (d: string) => async () => {
      try {
        const out = await this.api.tool("staging_decide", { item_ids: [item.id], decision: d, reason: reason.value });
        const r = (out.results ?? [])[0] ?? out;
        if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.error ?? out.detail ?? out.error));
        this.selected = "";
        await this.load();
        this.detailLocked = true;
        clear(this.detail, h("p", { class: "ok", role: "status" }, `${item.name}: ${d === "reject" ? "rejected" : "deferred"}.`));
      } catch (e) {
        clear(status, h("p", { class: "error" }, (e as Error).message));
      }
    };
    const members = (item.members ?? []) as string[];
    clear(this.detail,
      h("div", { class: "view-head" }, h("strong", {}, item.name)),
      h("p", {}, item.what_belongs ?? ""),
      item.acceptance_progress ? h("p", { class: "warn" },
        `Partly applied. Completed: ${(item.acceptance_progress.completed_paths ?? []).join(", ")}. `
        + "Finish acceptance in Settings → Topics & organisation after review. Rejecting or deferring does not undo those writes.") : null,
      item.duplicate_of ? h("p", { class: "warn" }, `Close to a topic you already have: ${item.duplicate_of}. Merge rather than add?`) : null,
      h("p", { class: "dim" }, `${item.coverage?.sources ?? members.length} of the ${item.coverage?.of ?? "?"} sources considered · proposed by ${item.proposed_by ?? "the clerk"}`),
      (item.aliases ?? []).length ? h("p", {}, h("strong", {}, "Also called: "), (item.aliases as string[]).join(", ")) : null,
      h("h4", {}, "Sources it would hold"),
      h("p", {}, members.flatMap((s, i) => [i ? ", " : "", h("a", { class: "wl", href: "#",
        onclick: (e: Event) => { e.preventDefault(); this.openNote(s); } }, s)])),
      h("p", { class: "note" }, "A proposal only: the topic list changes when you accept, rename or merge it in Settings → Topics & organisation."),
      reason,
      h("div", { class: "row2" },
        h("button", { class: "ghost", onclick: decide("reject") }, "Reject"),
        h("button", { class: "ghost", onclick: decide("defer") }, "Defer")),
      status);
  }

  /** A reference in the intake queue, not yet fetched, or whose capture failed (R7). */
  private showQueued(item: any): void {
    const reason = h("input", { type: "text", placeholder: "Why remove it", "aria-label": "Reason" }) as HTMLInputElement;
    const status = h("div", { role: "status" });
    const act = (tool: string, args: Record<string, unknown>, done: string) => async () => {
      try {
        const out = await this.api.tool(tool, args);
        const r = (out.results ?? [])[0] ?? out;
        if (out.error || r.error) throw new Error(String(r.error ?? out.detail ?? out.error));
        this.selected = "";
        await this.load();
        this.detailLocked = true;
        clear(this.detail, h("p", { class: "ok", role: "status" }, `${item.ref}: ${done}`));
      } catch (e) {
        clear(status, h("p", { class: "error" }, (e as Error).message));
      }
    };
    const remove = () => reason.value.trim()
      ? act("queue_remove", { item_ids: [item.id], reason: reason.value }, "removed; kept in quarantine with your reason.")()
      : clear(status, h("p", { class: "error" }, "Say why it is removed."));
    const f = item.found_for ?? {};
    clear(this.detail,
      h("div", { class: "view-head" }, h("strong", {}, item.ref)),
      h("p", {}, item.status === "failed" ? "Its capture failed: nothing was fetched." : "Queued for capture: not yet fetched."),
      item.failure ? h("p", { class: "warn" }, (() => {
        const stg = String(item.failure.stage ?? "").trim();
        const rsn = String(item.failure.reason ?? "").trim();
        return stg && !rsn.toLowerCase().startsWith(`${stg.toLowerCase()}:`) ? `${stg}: ${rsn}` : (rsn || stg);
      })()) : null,
      item.note ? h("p", {}, h("strong", {}, "Why: "), item.note) : null,
      h("p", { class: "dim" }, [item.requested_by ? `asked by ${item.requested_by}` : "",
        f.session ? `for ${f.session}${f.brief ? ` / ${f.brief}` : ""}` : "",
        item.queued_at ? `queued ${String(item.queued_at).slice(0, 10)}` : ""].filter(Boolean).join(" · ")),
      reason,
      h("div", { class: "row2" },
        item.status === "failed"
          ? h("button", { class: "primary", onclick: act("queue_retry", { item_ids: [item.id] }, "queued again.") }, "Retry capture")
          : null,
        h("button", { class: "ghost", onclick: remove }, "Remove from queue")),
      status);
  }
}

// -- search ----------------------------------------------------------------------

const INTENTS = [["all", "All — everything, grouped"], ["donor", "Reusable sources"],
  ["orient", "Topics & overview"], ["pattern", "Design patterns"],
  ["technique", "How a technique works"], ["data", "Datasets"], ["precedent", "Prior work"],
  ["made", "What this library made"], ["in_text", "Inside document text"]];
// Constraints apply to the source-shaped intents only (the engine's own rule).
const FILTERED = new Set(["all", "donor", "orient", "data"]);
const GROUP_LABEL: Record<string, string> = { orient: "Sources", pattern: "Patterns",
  made: "What this library made" };

/** The person's catalogue page: result-derived facets with counts on
 *  the left, summarised tiles on the right, the note beside it on a click. No ranking lives
 *  here - it calls the same `search` the agent does, with the same constraints. */
export class Search {
  readonly el = h("div", { class: "view search" });
  private facets = h("div", { class: "facets", "aria-label": "Filters" });
  private results = h("div", { class: "results", "aria-live": "polite" });
  private chosen: Record<string, string[]> = {};
  private last = { query: "", intent: "all", age: 0 };
  private requestGeneration = 0;
  // The library, or the library's work: staging, the threads, what was used and written
  private scope = "library";
  private queryInput: HTMLInputElement;
  private scopeSelect: HTMLSelectElement;
  private intentSelect: HTMLSelectElement;
  private split: HTMLElement;

  constructor(private api: Api, private openNote: (name: string) => void,
              private openStaged: (kind: string, id: string, status?: string) => void = () => {},
              private openSession: (id: string) => void = () => {}) {
    const query = h("input", { type: "search", placeholder: "What are you looking for?", "aria-label": "Search query" }) as HTMLInputElement;
    const intent = h("select", { "aria-label": "Intent" },
      INTENTS.map(([v, label]) => h("option", { value: v }, label))) as HTMLSelectElement;
    const age = h("select", { "aria-label": "Source date" },
      [["0", "any date"], ["365", "within a year"], ["1095", "within 3 years"]]
        .map(([v, label]) => h("option", { value: v }, label))) as HTMLSelectElement;
    const split = h("div", { class: "split" }, this.facets, this.results);
    this.split = split;
    const run = () => this.scope === "library"
      ? this.run(query.value, intent.value, Number(age.value)) : this.runWork(query.value);
    const scope = h("select", { "aria-label": "Search in", onchange: () => {
      // A prior request may still be in flight even when the new scope has no query.
      this.requestGeneration += 1;
      this.scope = scope.value;
      const lib = this.scope === "library";
      intent.style.display = age.style.display = lib ? "" : "none";
      this.facets.hidden = !lib;
      this.split.classList.toggle(cls("no-facets"), !lib);
      clear(this.facets);
      if (query.value.trim()) void run();
      else clear(this.results, h("p", { class: "dim" }, `Enter a search term above to search ${lib ? "the library" : this.scope}.`));
    } }, [["library", "the library"], ["staging", "staging"], ["sessions", "sessions"],
          ["activity", "activity"]].map(([v, label]) => h("option", { value: v }, label))) as HTMLSelectElement;
    intent.onchange = () => { if (query.value.trim()) void run(); };
    age.onchange = () => { if (query.value.trim()) void run(); };
    this.queryInput = query;
    this.scopeSelect = scope;
    this.intentSelect = intent;
    query.onkeydown = (e) => { if (e.key === "Enter") run(); };
    clear(this.results, h("p", { class: "dim" }, "Search across sources, concepts, and notes. Press Enter to run a search."));
    this.el.append(h("div", { class: "view-head" }, h("strong", {}, "Search")),
      h("div", { class: "row2 tight search-bar" }, query, h("button", { class: "primary", onclick: run }, "Search")),
      h("div", { class: "search-filters", role: "group", "aria-label": "Search filters" }, scope, intent, age),
      split);
  }

  /** Jump straight to library search with a pre-filled query (e.g. from Staging). */
  searchFor(term: string): void {
    this.queryInput.value = term;
    this.scopeSelect.value = "library";
    this.scopeSelect.dispatchEvent(new Event("change"));
    this.queryInput.focus();
  }

  activity(): void {
    const scope = this.el.querySelector<HTMLSelectElement>('select[aria-label="Search in"]')!;
    scope.value = "activity"; scope.dispatchEvent(new Event("change")); this.focus();
  }
  focus(): void { (this.el.querySelector("input") as HTMLInputElement | null)?.focus(); }

  /** Staging, sessions or activity (search_work): where was that seen? */
  private async runWork(query: string): Promise<void> {
    const generation = ++this.requestGeneration;
    const requestScope = this.scope;
    if (!query.trim()) {
      clear(this.facets);
      clear(this.results, h("p", { class: "dim" }, `Enter a search term to search ${requestScope}.`));
      this.queryInput.focus();
      return;
    }
    clear(this.facets);
    clear(this.results, h("p", { class: "dim" }, "Searching…"));
    try {
      const out = await this.api.tool("search_work", { query, scope: requestScope });
      if (generation !== this.requestGeneration || requestScope !== this.scope) return;
      if (out.error) throw new Error(String(out.detail ?? out.error));
      const rows = (out.results ?? []) as any[];
      const when = (w: unknown) => String(w ?? "").slice(0, 10);
      const row = (r: any) => requestScope === "staging"
        ? h("div", { class: "tile" },
            h("button", { class: "tile-btn", type: "button",
              onclick: () => this.openStaged(String(r.kind ?? "source"), String(r.id ?? ""), String(r.status ?? "")) },
              h("strong", {}, r.name || r.id), " ",
              h("span", { class: "dim" }, `· ${r.kind} · ${r.status} · ${when(r.when)}`)))
        : requestScope === "sessions"
        ? h("div", { class: "tile" },
            h("button", { class: "tile-btn", type: "button",
              onclick: () => this.openSession(String(r.session ?? r.id ?? "")) },
              h("strong", {}, r.question || r.session), " ",
              h("span", { class: "dim" }, `· ${r.purpose} · ${r.status} in ${r.phase} · ${when(r.when)} · ${r.session}`)))
        : h("div", { class: "tile" }, `${r.what} `,
            h("a", { class: "wl", href: "#", onclick: (e: Event) => { e.preventDefault(); this.openNote(r.target); } }, r.target),
            h("span", { class: "dim" }, `${r.detail && r.detail !== r.target ? ` · ${r.detail}` : ""} · ${when(r.when)} · ${r.session}`));
      clear(this.results, rows.length ? rows.map(row) : h("p", { class: "dim" }, `Nothing in ${requestScope} matches.`));
    } catch (e) {
      if (generation !== this.requestGeneration || requestScope !== this.scope) return;
      clear(this.results, h("p", { class: "error" }, (e as Error).message));
    }
  }

  private async run(query: string, intent: string, age = this.last.age): Promise<void> {
    const generation = ++this.requestGeneration;
    if (!query.trim()) {
      clear(this.facets);
      clear(this.results, h("p", { class: "dim" }, "Enter a search term to search the library."));
      this.queryInput.focus();
      return;
    }
    if (query !== this.last.query || intent !== this.last.intent) this.chosen = {};
    this.last = { query, intent, age };
    clear(this.results, h("p", { class: "dim" }, "Searching…"));
    const constraints = FILTERED.has(intent)
      ? Object.fromEntries(Object.entries(this.chosen).map(([axis, values]) => [axis, [...values]]))
      : {};
    try {
      const out = await this.api.tool("search", { query, intent, limit: 20, constraints,
        ...(age ? { max_age_days: age } : {}) });
      if (generation !== this.requestGeneration || this.scope !== "library") return;
      if (out.error) throw new Error(String(out.detail ?? out.error));
      this.paintFacets(out, intent);
      this.paintResults(out, query, intent);
    } catch (e) {
      if (generation !== this.requestGeneration || this.scope !== "library") return;
      clear(this.results, h("p", { class: "error" }, (e as Error).message));
    }
  }

  private paintFacets(out: any, intent: string): void {
    const axes = Object.entries((out.facets ?? {}) as Record<string, { value: string; count: number }[]>);
    const picked = Object.values(this.chosen).reduce((n, v) => n + v.length, 0);
    const toggle = (axis: string, value: string) => () => {
      const now = new Set(this.chosen[axis] ?? []);
      if (now.has(value)) now.delete(value); else now.add(value);
      this.chosen = { ...this.chosen, [axis]: [...now] };
      if (!now.size) delete this.chosen[axis];
      void this.run(this.last.query, this.last.intent);
    };
    clear(this.facets,
      !FILTERED.has(intent) ? h("p", { class: "dim" }, "Filters apply to sources: choose everything, donor, orient or data.")
        : axes.length || picked ? null : h("p", { class: "dim" }, "Filters appear here from what the search returns."),
      picked ? h("button", { class: "ghost", onclick: () => { this.chosen = {}; void this.run(this.last.query, this.last.intent); } },
        `Clear filters (${picked})`) : null,
      // A chosen value stays listed even when it now matches nothing, so it can be cleared.
      Object.entries(this.chosen).filter(([axis]) => !axes.some(([a]) => a === axis))
        .map(([axis, values]) => h("div", { class: "facet" }, h("h4", {}, axis.replace(/_/g, " ")),
          values.map((v) => h("button", { class: "chip", "aria-pressed": "true", onclick: toggle(axis, v) }, `${v} ✕`)))),
      axes.map(([axis, values]) => h("div", { class: "facet" }, h("h4", {}, axis.replace(/_/g, " ")),
        values.slice(0, 12).map((v) => h("button", {
          class: "chip", "aria-pressed": String((this.chosen[axis] ?? []).includes(v.value)),
          onclick: toggle(axis, v.value),
        }, `${v.value} `, h("span", { class: "dim" }, String(v.count)))))));
  }

  private paintResults(out: any, query: string, intent: string): void {
    const rows = (out.results ?? []) as any[];
    const feedback = (r: any, verdict: string, rank: number) =>
      this.api.tool("search_feedback", { query, note: r.name, verdict, intent: r.fields?.intent ?? intent, rank })
        .catch(() => undefined);
    const tile = (r: any, rank: number) => {
      const f = r.fields ?? {};
      const virtualTopic = r.kind === "topic" && !f.path && !f.note;
      const headControl = virtualTopic
        ? h("button", { class: "wl", type: "button", title: `Filter library search by topic: ${r.name}`,
            onclick: () => {
              const nextIntent = FILTERED.has(intent) ? intent : "all";
              if (nextIntent !== intent) this.intentSelect.value = nextIntent;
              this.chosen = { ...this.chosen, topic: [String(r.name)] };
              void this.run(this.last.query, nextIntent, this.last.age);
            } }, r.name)
        : h("a", { class: "wl", href: "#", onclick: (e: Event) => {
            e.preventDefault();
            void feedback(r, "opened", rank);
            this.openNote(f.path ?? f.note ?? r.name);
          } }, r.name);
      const card: HTMLElement = h("div", { class: "tile" },
        h("div", { class: "tile-head" },
          headControl, " ",
          h("span", { class: "dim" }, [r.kind, f.kind && f.kind !== r.kind ? f.kind : "", f.topic].filter(Boolean).join(" · ")),
          f.read_depth ? " " : null,
          f.read_depth ? h("span", { class: `depth ${String(f.read_depth).split(" ")[0]}`,
            title: (f.not_examined ?? []).join("; ") || "how much of the source was read" }, `read: ${f.read_depth}`) : null),
        f.bottom_line ? h("p", {}, f.bottom_line) : f.excerpt ? h("p", {}, f.excerpt) : null,
        h("small", { class: "dim" }, inline(String(r.why ?? ""), this.openNote)),
        // The grains beneath a source (SM-2/3/4): where inside it, how to reach it, what
        // it relates to - shown beside the result, never folded into its rank.
        (f.components ?? []).length ? h("p", { class: "inside" }, "Inside: ",
          (f.components as any[]).map((c, i) => h("span", {}, i ? " · " : "", h("code", {}, c.address),
            h("span", { class: "dim" }, ` (${(c.matched ?? []).join(", ")})`)))) : null,
        (f.access_points ?? []).length ? h("div", { class: "access" },
          (f.access_points as any[]).map((p) => h("div", {}, h("code", {}, p.url), h("span", { class: "dim" },
            p.checked_at === "never" ? " · not checked"
              : ` · ${p.reachable ? "answered" : "did not answer"} (${p.status}) · checked ${String(p.checked_at).slice(0, 10)}`))),
          h("button", { class: "ghost", onclick: async () => {
            await this.api.tool("verify_access", { source: r.name });
            void this.run(this.last.query, this.last.intent);
          } }, "Check access")) : null,
        (f.examples ?? []).length || (f.neighbours ?? []).length ? h("p", { class: "dim" },
          (f.examples ?? []).length ? "Used by: " : "", (f.examples ?? []).flatMap((n: string, i: number) =>
            [i ? ", " : "", h("a", { class: "wl", href: "#", onclick: (e: Event) => { e.preventDefault(); this.openNote(n); } }, n)]),
          (f.neighbours ?? []).length ? `${(f.examples ?? []).length ? " · " : ""}Near: ${(f.neighbours as string[]).join(", ")}` : "") : null,
        h("div", { class: "row2 tight" },
          h("button", { class: "ghost", title: "Logged only: it never changes ranking", onclick: () => {
            void feedback(r, "dismissed", rank);
            card.classList.add(cls("dismissed"));
          } }, "Not relevant")));
      return card;
    };
    const isVirtualTopic = (r: any) => r.kind === "topic" && !r.fields?.path && !r.fields?.note;
    const virtualTopics = rows.filter(isVirtualTopic);
    const contentRows = rows.filter((r) => !isVirtualTopic(r));
    const rawGroups: [string, any[]][] = intent === "all"
      ? (out.ran ?? []).map((i: string) => [i, contentRows.filter((r) => r.fields?.intent === i)])
      : [["", contentRows]];
    const visibleGroups = intent === "all" ? rawGroups.filter(([, rs]) => rs.length > 0) : rawGroups;
    const emptyLabels = intent === "all"
      ? rawGroups.filter(([, rs]) => rs.length === 0).map(([i]) => GROUP_LABEL[i] ?? i)
      : [];
    const topicBar = virtualTopics.length ? h("div", { class: "related-topics" },
      h("span", { class: "dim" }, "Related topics:"),
      virtualTopics.map((r) => h("button", {
        class: "chip", type: "button", title: `Filter library search by topic: ${r.name}`,
        onclick: () => {
          const nextIntent = FILTERED.has(intent) ? intent : "all";
          if (nextIntent !== intent) this.intentSelect.value = nextIntent;
          this.chosen = { ...this.chosen, topic: [String(r.name)] };
          void this.run(this.last.query, nextIntent, this.last.age);
        },
      }, r.name, r.fields?.count ? h("span", { class: "dim" }, String(r.fields.count)) : null))) : null;
    const removed = (out.removed_by_filters ?? []) as string[];
    clear(this.results,
      h("p", { class: "verdict" }, String(out.coverage?.sentence ?? out.verdict ?? "")),
      removed.length ? h("p", { class: "warn" }, `Your filters removed these top candidates: ${removed.join(", ")}.`) : null,
      topicBar,
      contentRows.length ? visibleGroups.map(([i, rs]) => h("section", { class: "group" },
        i ? h("h3", {}, `${GROUP_LABEL[i] ?? i} · ${rs.length}`) : null,
        rs.map((r, n) => tile(r, n + 1)))) :
        h("p", { class: "dim" }, "Nothing held matches."),
      emptyLabels.length && contentRows.length
        ? h("p", { class: "dim small" }, `No matches in ${emptyLabels.join(", ")}.`) : null,
      out.ran ? h("p", { class: "dim small" }, `Ran: ${(out.ran as string[]).join(", ")} — each answers in its own shape.`) : null,
      out.next_step ? h("p", { class: "note" }, String(out.next_step)) : null);
  }
}
