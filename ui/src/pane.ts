// The document pane beside the chat: the session's plan, or a vault note
// rendered as Markdown. The ⋮ menu switches to the plan, reopens a recent
// note, browses the vault's folders, or renames/moves the open note. Links
// inside a note open here too.

import type { Api } from "./api";
import { WorkBoard } from "./work";
import { clear, h, sel } from "./dom";
import { render } from "./markdown";
import { reader, runIcon, speakerIcon } from "./speech";
import { renderCatalogue } from './catalogue';
import { askText, codeHeader, parseRange, renderCode, type LineRange } from "./codeview";

const RECENT = 8;

export class DocPane {
  readonly el = h("aside", { class: "lib-pane", "aria-label": "Document" });
  private crumbs = h("div", { class: "pane-crumbs" });
  private menuButton = h("button", { class: "icon-btn", title: "Note actions",
    "aria-label": "Note actions", "aria-haspopup": "true", "aria-expanded": "false" }, "⋮");
  private menu = h("div", { class: "pane-menu", hidden: true, role: "menu" });
  // Text to speech, mode B: read the open document aloud (slot 5).
  // A person's run (EXECUTION_SANDBOX_ONLY): only for a script file (.py, .sh) - never a
  // note or text - in the air-gapped sandbox; what it wrote lands on its own pad.
  private runButton: HTMLElement = h("button", { class: "icon-btn run", hidden: true,
    title: "Run this script in the sandbox (no network; it can write only to its landing pad)",
    "aria-label": "Run this script", onclick: () => void this.runScript() }, runIcon());
  private runOutput = h("div", { class: "run-output" });
  private speakButton: HTMLElement = h("button", { class: "icon-btn speak", hidden: true,
    title: "Read this document", "aria-label": "Read this document",
    onclick: () => {
      if (this.current.kind === "doc") void reader.toggle({ path: this.current.path }, this.speakButton);
    } }, speakerIcon());
  private body = h("div", { class: "pane-body" });
  private recent: { path: string; name: string }[] = [];
  private version = 0;
  private switcher = h("div",{class:"pane-views",role:"group","aria-label":"Pane view"});
  private compact = h("select",{"aria-label":"Pane view"}) as HTMLSelectElement;
  private current: {kind:"browse"} | {kind:"page"} | { kind: "plan" } | { kind: "agenda" } | {kind:"work"} | { kind: "doc"; path: string; name: string; readOnly?: boolean; script?: boolean; sourcePath?: string } = { kind: "plan" };
  private browsing = "";
  /** While the person is choosing a file for the chat: a click on a file hands it back. */
  private pick: { prompt: string; done: (reference: string) => void } | null = null;

  /** `onMoved`: a note was renamed, so links to it elsewhere (the chat) can follow.
   *  `currentProject`: the open session's pursuit, if any - drives the ⋮ menu's Desk
   *  section and which pursuit a note opened here is touched against. */
  constructor(private api: Api, private plan: HTMLElement, private vaultName: () => string,
              private onClose: () => void,
              private onMoved: (oldName: string, newName: string) => void = () => undefined,
              private currentProject: () => string = () => "",
              private currentSession: () => string = () => "",
              private openCheckpoints: () => void = () => undefined,
              private openStaging: () => void = () => undefined,
              private openMethods: () => void = () => undefined,
              private onWorkAdd: () => void = () => {}) {
    this.workBoard = new WorkBoard(this.api, this.onWorkAdd);
    this.menuButton.onclick = () => this.toggleMenu();
    const change = (view: string) => {
      this.showMenu(false);
      if (view === "Note" && this.recent.length) void this.open(this.recent[0].path);
      else if (view === "Plan") this.showPlan();
      else if (view === "This week") void this.showAgenda();
      else if (view === "Work") void this.showWork();
      else void this.showBrowse();
    };
    for (const view of ["Note","Browse","Plan","This week","Work"]) {
      this.switcher.append(h("button",{class:"ghost",onclick:()=>change(view)},view));
      this.compact.append(h("option",{value:view},view));
    }
    this.compact.onchange = () => change(this.compact.value);
    this.el.append(this.switcher,h("label",{class:"pane-view-select"},"View ",this.compact),
      h("div", { class: "pane-head" }, this.crumbs,
        h("div", { class: "pane-actions" }, this.runButton, this.speakButton, this.menuButton,
          h("button", { class: "icon-btn", title: "Close the pane", "aria-label": "Close the pane",
            onclick: () => this.onClose() }, "✕")),
        this.menu),
      this.body);
    // MF-008: named, so dispose() removes them; they used to outlive a remount.
    document.addEventListener("click", this.onDocumentClick);
    document.addEventListener("keydown", this.onDocumentKey);
    this.showPlan();
  }

  private readonly onDocumentClick = (e: MouseEvent) => {
    if (!this.menu.hidden && !e.composedPath().includes(this.menu) && !e.composedPath().includes(this.menuButton)) {
      this.showMenu(false);
    }
  };

  /** Escape closes the open menu and is consumed; otherwise it passes by. */
  private readonly onDocumentKey = (e: KeyboardEvent) => {
    if (e.key !== "Escape" || this.menu.hidden) return;
    this.showMenu(false); this.menuButton.focus();
    e.preventDefault();
    e.stopPropagation();
  };

  dispose(): void {
    this.workBoard.dispose();
    document.removeEventListener("click", this.onDocumentClick);
    document.removeEventListener("keydown", this.onDocumentKey);
  }

  get showingPlan(): boolean { return this.current.kind === "plan"; }
  get showingWork(): boolean { return this.current.kind === "work"; }
  private workBoard: WorkBoard;
  workChanged(): void { if (this.showingWork) this.workBoard.workChanged(); }
  async showWork(): Promise<void> {
    this.mark("Work"); this.current = {kind:"work"};
    this.speakButton.hidden = this.runButton.hidden = true;
    clear(this.crumbs, h("span", {class:"crumb-here"}, "Work"),
      h("span", {class:"dim"}, ` · ${this.vaultName()}`));
    clear(this.body, this.workBoard.el);
    await this.workBoard.load();
  }

  /** Browse the library to choose one file for the chat. The pane opens on Browse with `prompt`
   *  as its hint; a click on a file (or "Link this folder") hands back its reference instead of
   *  opening it, and Cancel leaves. This is the one place to navigate to a file. */
  pickFile(prompt: string, done: (reference: string) => void): void {
    this.pick = { prompt, done };
    this.showMenu(false);
    void this.showBrowse();
  }

  /** The pane closed or the library changed: a pick that was waiting is over (stress F-14). */
  cancelPick(): void {
    this.pick = null;
  }

  private finishPick(reference: string): void {
    const picked = this.pick;
    this.pick = null;
    void this.showBrowse();
    picked?.done(reference);
  }

  /** A generated page (the skill registry): Markdown shown like a note, its links opening notes here. */
  showPage(title: string, markdown: string): void {
    this.pick = null;
    this.mark("Note"); this.current = { kind: "page" };
    this.menuButton.hidden = this.speakButton.hidden = this.runButton.hidden = true;
    clear(this.crumbs, h("span", { class: "crumb-here" }, title));
    clear(this.body, h("article", { class: "doc" }, h("h1", { class: "doc-title" }, title),
      render(markdown, (t) => void this.open(t), { frontmatter: false })));
    this.body.scrollTop = 0;
  }

  private mark(view: string): void {
    if (view !== "Work") this.workBoard.dispose();
    this.version++;
    if (view !== "Browse") this.pick = null;           // choosing a file ends when the pane moves on
    this.compact.value = view;
    this.compact.options[0].disabled = !this.recent.length && view !== "Note";
    this.switcher.querySelectorAll("button").forEach(b=>{
      b.disabled = b.textContent === "Note" && this.compact.options[0].disabled;
      b.setAttribute("aria-pressed", String(b.textContent === view));
    });
    this.menuButton.hidden = view !== "Note";
    this.showMenu(false);
  }
  showPlan(): void {
    this.mark("Plan"); this.current = { kind: "plan" };
    this.speakButton.hidden = true;
    this.runButton.hidden = true;
    clear(this.crumbs, h("span", { class: "crumb-here" }, "Plan"),
      h("span", { class: "dim" }, " · the session this chat is working in"));
    clear(this.body, this.plan);
    this.body.scrollTop = 0;
  }

  /** "This week": every open, dated task across the vault, computed fresh -
   *  no daemon, nothing kept in sync. */
  async showAgenda(): Promise<void> {
    this.mark("This week"); const version = this.version; this.current = { kind: "agenda" };
    this.speakButton.hidden = true;
    this.runButton.hidden = true;
    clear(this.crumbs, h("span", { class: "crumb-here" }, "This week"),
      h("span", { class: "dim" }, " · open, dated tasks across the vault"));
    clear(this.body, h("p", { class: "dim pad" }, "Loading…"));
    try {
      const out = await this.api.tool("agenda", {});
      if (version !== this.version) return;
      if (out.error) throw new Error(String(out.detail ?? out.error));
      const groups: [string, string][] = [["overdue", "Overdue"], ["today", "Today"],
        ["this_week", "This week"], ["later", "Later"], ["undated", "No date"]];
      const rows = (tasks: { note: string; path: string; text: string; due: string | null }[]) =>
        h("ul", {}, tasks.map((t) => h("li", {},
          h("a", { class: "wl", href: "#", onclick: (e: Event) => { e.preventDefault(); void this.open(t.path); } }, t.note),
          ": ", t.text, t.due ? h("small", {}, ` 📅 ${t.due}`) : null)));
      const sections = groups.map(([key, label]) => {
        const tasks = (out[key] ?? []) as { note: string; path: string; text: string; due: string | null }[];
        return tasks.length ? h("section", {}, h("h4", {}, `${label} (${tasks.length})`), rows(tasks)) : null;
      });
      // What the one agenda also holds (M3): decisions waiting on a person, open tickets, read work awaiting
      // acceptance and a capture queue nobody has run. The tool returned them; this view showed none of
      // them, so a held claim's ticket was invisible (release test run, 29 November).
      const decisions = (out.decisions ?? []) as { type: string; scope: string; requester?: string; since?: string }[];
      const tickets = (out.tickets ?? []) as { id?: string; title: string; scope: string; summary: string; owner: string;
        overdue?: boolean; review_by?: string }[];
      const waiting = out.awaiting_acceptance as { count: number; oldest_days?: number; owner?: string; overdue?: boolean } | undefined;
      const queued = out.queued_for_capture as { count: number; oldest_days?: number; owner?: string; next?: string } | undefined;
      const attention = [
        decisions.length ? h("section", {}, h("h4", {}, `Decisions waiting for you (${decisions.length})`),
          h("ul", {}, decisions.map((d) => h("li", {},
            h("button", { class: "wl", type: "button", onclick: () => this.openCheckpoints() }, d.type.replace(/_/g, " ")),
            ": ", d.scope,
            d.requester ? h("small", {}, ` · asked by ${d.requester}`) : null)))) : null,
        tickets.length ? h("section", {}, h("h4", {}, `Open tickets (${tickets.length})`),
          h("ul", {}, tickets.map((t) => {
            const titleLabel = t.title === "Oracle review" ? "Independent review (Oracle)" : t.title;
            const scopeLabel = t.scope
              ? String(t.scope).replace(/\boffering:[^/\s]+\/claim:(\d+)/gi, "Offering claim $1")
              : "";
            const fullSummary = t.id ? `${t.title} (#${String(t.id).slice(-6)})` : t.title;
            return h("li", {},
              h("details", { class: "agenda-ticket" },
                h("summary", { title: fullSummary }, h("strong", {}, titleLabel),
                  scopeLabel ? h("span", { class: "dim", title: t.scope }, ` · ${scopeLabel}`) : null),
                h("p", {}, t.summary,
                  h("small", {}, ` · owner ${t.owner}${t.review_by ? `, review by ${t.review_by.slice(0, 10)}` : ""}${t.overdue ? " · overdue" : ""}`))));
          }))) : null,
        waiting?.count ? h("section", {}, h("h4", {}, `Read, awaiting acceptance (${waiting.count})`),
          h("p", { class: "dim" }, `Oldest ${waiting.oldest_days ?? 0} day(s)${waiting.owner ? `, owner ${waiting.owner}` : ""}${waiting.overdue ? " · past its review date" : ""}. `,
            h("button", { class: "ghost", type: "button", onclick: () => this.openStaging() }, "Open Staging"))) : null,
        queued?.count ? h("section", {}, h("h4", {}, `Queued for capture (${queued.count})`),
          h("p", { class: "dim" }, queued.next ?? "Nothing has captured these yet.")) : null,
      ];
      const empty = groups.every(([key]) => !(out[key] ?? []).length) && attention.every((x) => !x);
      clear(this.body, h("div", { class: "pad agenda" },
        empty ? h("p", { class: "dim" }, "Nothing open: no checkbox tasks, decisions, tickets or waiting work.") : [...attention, ...sections]));
    } catch (e) {
      if (version === this.version) clear(this.body, h("div", { class: "pad" }, h("p", { class: "error" }, (e as Error).message)));
    }
    this.body.scrollTop = 0;
  }

  /** A vault path (with or without .md) or a bare note name. */
  async open(target: string): Promise<void> {
    // `project:<folder id>/<path>[#L12-L20]` is a file in an allowed project folder.
    const projectRef = /^project:([^/]+)\/(.+)$/i.exec(target);
    if (projectRef) return this.openProject(projectRef[1], projectRef[2]);
    const version = ++this.version; this.menuButton.hidden = this.speakButton.hidden = this.runButton.hidden = true;
    clear(this.body, h("p", { class: "dim pad" }, `Opening ${target}…`));
    let doc: any;
    try {
      doc = await this.api.get(`/api/file?path=${encodeURIComponent(target)}`);
    } catch (e) {
      if (version !== this.version) return;
      clear(this.crumbs, h("span", { class: "crumb-here" }, target));
      clear(this.body, h("div", { class: "pad" }, h("p", { class: "error" }, (e as Error).message),
        h("p", { class: "dim" }, "Names are exact. Choose Browse, or ask the librarian for the path.")));
      return;
    }
    if (version !== this.version) return;
    this.mark("Note"); this.current = { kind: "doc", path: doc.path, name: doc.name,
      readOnly: Boolean(doc.read_only), script: Boolean(doc.script), sourcePath: doc.source_path || doc.path };
    this.speakButton.hidden = Boolean(doc.script) || Boolean(doc.read_only);
    this.runButton.hidden = !doc.script;
    this.browsing = doc.path.split("/").slice(0,-1).join("/");
    this.recent = [{ path: doc.path, name: doc.name }, ...this.recent.filter((r) => r.path !== doc.path)].slice(0, RECENT);
    const project = this.currentProject();
    if (project) this.api.tool("desk_touch", { project, note: doc.name }).catch(() => undefined);
    if (doc.read_only) clear(this.crumbs, h('span', {class:'crumb-here'}, doc.source_path || doc.name));
    else this.paintCrumbs(doc.path);
    if (doc.script) {
      // A script is shown as it is - never rendered - with its last run below it.
      clear(this.runOutput);
      const language = String(doc.language || (String(doc.name).endsWith(".sh") ? "shell" : "python"));
      clear(this.body, h("article", { class: "doc" }, h("h1", { class: "doc-title" }, doc.name),
        this.codeBlock({ name: doc.name, path: doc.path, text: String(doc.text ?? ""), language,
          size: Number(doc.size ?? String(doc.text ?? "").length), lines: Number(doc.lines ?? 0),
          note: doc.encoding_note, cite: doc.path }), this.runOutput));
      this.body.scrollTop = 0;
      return;
    }
    const rendered = render(doc.text, (t) => void this.open(t), { frontmatter: true });
    // A note that opens with its own title heading keeps it as the title.
    const own = Array.from(rendered.children).find((el) => !el.matches(sel("table.props")));
    const titled = own?.tagName === "H2" && own.textContent?.trim().toLowerCase() === String(doc.name).toLowerCase();
    if (titled) own!.remove();
    clear(this.body, h("article", { class: "doc" }, h("h1", { class: "doc-title" }, doc.name),
      doc.read_only ? h('p', {class:'note'}, 'Read-only attached document') : null,
      doc.catalogue ? renderCatalogue(doc.catalogue, (source, filename)=>this.api.downloadOriginal(source, filename)) : null, rendered));
    this.body.scrollTop = 0;
  }

  /** A file in an allowed project folder, in the code viewer (read-only). `reference` may end in
   *  `#L12-L20`: that range is selected and scrolled to. */
  async openProject(root: string, reference: string): Promise<void> {
    const { path, range } = parseRange(reference);
    const version = ++this.version; this.menuButton.hidden = this.speakButton.hidden = this.runButton.hidden = true;
    clear(this.body, h("p", { class: "dim pad" }, `Opening ${path}…`));
    let doc: any;
    try {
      doc = await this.api.get(`/api/project/file?root=${encodeURIComponent(root)}&path=${encodeURIComponent(path)}`);
    } catch (e) {
      if (version !== this.version) return;
      clear(this.crumbs, h("span", { class: "crumb-here" }, path));
      clear(this.body, h("div", { class: "pad" }, h("p", { class: "error" }, (e as Error).message)));
      return;
    }
    if (version !== this.version) return;
    this.mark("Note");
    this.current = { kind: "doc", path: doc.path, name: doc.name, readOnly: true, sourcePath: doc.path };
    clear(this.crumbs, h("span", { class: "crumb-here" }, `${doc.project || root}/${doc.path}`));
    clear(this.body, h("article", { class: "doc" }, h("h1", { class: "doc-title" }, doc.name),
      h("p", { class: "note" }, "Read-only project file"),
      this.codeBlock({ name: doc.name, path: doc.path, text: String(doc.text ?? ""), language: String(doc.language || "text"),
        size: Number(doc.size ?? 0), lines: Number(doc.lines ?? 0), note: doc.encoding_note,
        revision: doc.revision, cite: `project:${doc.root || root}/${doc.path}`, range })));
    this.body.scrollTop = 0;
  }

  /** The viewer plus its header. Choosing lines offers "Ask about these lines": the excerpt goes to
   *  the composer as quoted data with a citation, never as an instruction. */
  private codeBlock(info: { name: string; path: string; text: string; language: string; size: number;
      lines: number; note?: string; revision?: string; cite: string; range?: LineRange | null }): HTMLElement {
    const lines = info.lines || info.text.split("\n").length;
    return h("div", { class: "codeview-wrap" },
      codeHeader({ language: info.language, lines, size: info.size, revision: info.revision,
        path: info.path, note: info.note }),
      renderCode({ text: info.text, language: info.language, range: info.range ?? null,
        onAsk: (range, excerpt) => {
          const cite = `${info.cite}#L${range.from}${range.to > range.from ? `-L${range.to}` : ""}`;
          this.onAskLines(`${info.name} ${range.from === range.to ? `L${range.from}` : `L${range.from}-${range.to}`}`,
            askText(cite, excerpt, info.language, info.revision));
        } }));
  }

  /** Set by the host: the chat takes a quoted line range from the viewer. */
  onAskLines: (label: string, raw: string) => void = () => undefined;

  /** Run the open script in the sandbox, as the person's own action, and show what came
   *  back: exit code, output, and what landed on its pad. */
  private async runScript(): Promise<void> {
    if (this.current.kind !== "doc") return;
    const path = this.current.path;
    (this.runButton as HTMLButtonElement).disabled = true;
    clear(this.runOutput, h("p", { class: "dim" }, "Running in the sandbox (no network)…"));
    try {
      const r = await this.api.post("/api/sandbox/run_file", { path });
      if (r.error) {
        clear(this.runOutput, h("p", { class: "error" }, String(r.detail ?? r.error)));
      } else {
        const files = (r.files ?? []) as { name: string; bytes: number }[];
        clear(this.runOutput,
          h("h4", {}, `Run ${r.run}: exit ${r.exit_code}${r.timed_out ? " (stopped: too long)" : ""}`),
          r.stdout ? h("pre", { class: "code" }, h("code", {}, r.stdout)) : null,
          r.stderr ? h("pre", { class: "code err" }, h("code", {}, r.stderr)) : null,
          h("p", { class: "dim" }, r.output?.kept === false ? "Output was not kept. See the run notes below." : files.length
            ? `Landed in ${r.landing}: ${files.map((f) => `${f.name} (${f.bytes} bytes)`).join(", ")}. Nothing there is run or imported.`
            : "Nothing landed."),
          ...(r.notes ?? []).map((n: string) => h("p", { class: "dim" }, n)));
      }
    } catch (e) {
      clear(this.runOutput, h("p", { class: "error" }, (e as Error).message));
    }
    (this.runButton as HTMLButtonElement).disabled = false;
  }

  private paintCrumbs(path: string): void {
    const parts = path.split("/");
    const out: (Node | string)[] = [];
    parts.forEach((part, i) => {
      out.push(h("span", { class: "sep" }, "/"));
      if (i === parts.length - 1) {
        out.push(h("span", { class: "crumb-here" }, part));
      } else {
        const dir = parts.slice(0, i + 1).join("/");
        out.push(h("button", { class: "crumb-dir", title: `Browse ${dir}`,
          onclick: () => { this.browsing = dir; void this.showBrowse(); } }, part));
      }
    });
    clear(this.crumbs, out);
  }

  // -- the ⋮ menu ------------------------------------------------------------
  private toggleMenu(): void {
    if (this.menu.hidden && this.current.kind === "doc") {
      this.browsing = this.current.path.split("/").slice(0, -1).join("/");
    }
    this.showMenu(this.menu.hidden !== false);
  }

  private showMenu(on: boolean): void {
    this.menu.hidden = !on;
    this.menuButton.setAttribute("aria-expanded", String(on));
    if (on) void this.paintMenu();
  }

  private async paintMenu(): Promise<void> {
    const item = (label: string, small: string, action: () => void, cls = "") => h("button", {
      class: `menuitem ${cls}`, role: "menuitem", onclick: action }, label, small ? h("small", {}, small) : null);
    const vault = this.vaultName();
    const obsidian = this.current.kind === "doc" && !this.current.readOnly && !this.current.script && vault
      ? `obsidian://open?vault=${encodeURIComponent(vault)}&file=${encodeURIComponent(this.current.path)}` : "";
    const doc = this.current.kind === "doc" ? this.current : null;
    if (!doc) return;
    clear(this.menu, obsidian ? h("a",{class:"menuitem",href:obsidian,role:"menuitem"},"Open this note in Obsidian") : null,
      doc.readOnly || doc.script ? null : item("Rename or move…","Links follow the note",()=>this.paintMove(doc),"move"),
      item("Copy path",doc.sourcePath || doc.path,async()=>{
        const targetPath = doc.sourcePath || doc.path;
        try {
          await navigator.clipboard.writeText(targetPath);
          this.showMenu(false);
          this.menuButton.focus();
          const toast = h("span", { class: "ok", role: "status", style: "margin-left:8px;font-size:12px;" }, "Copied path");
          this.crumbs.append(toast);
          window.setTimeout(() => toast.remove(), 1800);
        } catch {
          this.menu.append(h("p", { role: "status" }, targetPath));
        }
      }));
    this.menu.querySelector<HTMLElement>("a,button")?.focus();
  }

  private async showBrowse(): Promise<void> {
    const doc = this.recent[0] ?? null;
    this.current = {kind:"browse"}; this.mark("Browse");
    const version = this.version;
    this.runButton.hidden = this.speakButton.hidden = true;
    clear(this.crumbs,"Browse");
    const browser = h("div",{class:"pane-browser pad"}); clear(this.body,browser);
    const item = (label:string,small:string,action:()=>void,cls="") => h("button",{class:"menuitem "+cls,onclick:action},label,small ? h("small",{},small) : null);
    const folder = h("div",{class:"pane-folder"}), desk = h("div",{class:"pane-desk"}),
      lenses = h("div",{class:"pane-lenses"}, h("p", { class: "dim" }, "Loading lenses…"));
    const picking = this.pick !== null;
    const project = picking ? "" : this.currentProject(), session = picking ? "" : this.currentSession();
    clear(browser,
      this.pick ? h("div", { class: "pane-pick", role: "status" }, h("strong", {}, this.pick.prompt),
        h("button", { class: "ghost", onclick: () => { this.pick = null; void this.showBrowse(); } }, "Cancel")) : null,
      project ? h("h4", {}, `Desk — ${project}`) : null,
      project ? desk : null,
      session ? h("h4", {}, "Lenses — this thread") : null,
      session ? lenses : null,
      this.recent.length ? h("h4", {}, "Recent") : null,
      this.recent.map((r) => item(r.name, r.path, () => {
        this.showMenu(false);
        if (this.pick) this.finishPick(`[[${r.name}]]`); else void this.open(r.path);
      })),
      h("h4", {}, "Browse"), folder);
    if (project) void this.paintDesk(desk, project, item, doc);
    if (session) void this.paintLenses(lenses, session, version);
    try {
      const listing = await this.api.get(`/api/files?dir=${encodeURIComponent(this.browsing)}`);
      if (version !== this.version) return;
      const up = listing.dir ? listing.dir.split("/").slice(0, -1).join("/") : null;
      clear(folder,
        h("div", { class: "folder-path" }, `/${listing.dir}`),
        up !== null ? item(`↑ ${up ? up.split("/").pop() : "the vault"}`, "", () => { this.browsing = up; void this.showBrowse(); }, "dir up") : null,
        this.pick && listing.dir ? item("Link this folder", "", () => this.finishPick(`\`${listing.dir}/\``), "dir") : null,
        (listing.entries as any[]).map((e) => e.kind === "dir"
          ? item(`${e.name}/`, "", () => { this.browsing = e.path; void this.showBrowse(); }, "dir")
          : item(e.name, "", () => {
            this.showMenu(false);
            if (this.pick) this.finishPick(`[[${e.name}]]`); else void this.open(e.path);
          }, "file")),
        listing.entries.length ? null : h("p", { class: "dim" }, "No notes here."));
    } catch (e) {
      if (version !== this.version) return;
      this.browsing = "";
      clear(folder, h("p", { class: "error" }, (e as Error).message));
    }
  }

  /** Accepted lenses for this thread: the adopted ones (each an instruction
   *  in the model's prompt until dropped), then the rest with what each
   *  catches and when not to use it. Adopting is the person's choice - this
   *  pane calls as the person - and a thread holds at most three. */
  private async paintLenses(host: HTMLElement, session: string, version = this.version): Promise<void> {
    try {
      const [status, out] = await Promise.all([
        this.api.tool("session_status", {}, session),
        this.api.tool("lens_suggest", { limit: 12 }, session)]);
      if (version !== this.version) return;
      if (out.error) throw new Error(String(out.detail ?? out.error));
      const adopted = new Set<string>((status.lenses ?? []) as string[]);
      const all = (out.lenses ?? []) as { id: string; name: string; source: string; catches: string; not_when: string }[];
      const toggle = (id: string) => async () => {
        try {
          const r = await this.api.tool(adopted.has(id) ? "lens_drop" : "lens_adopt", { lens_id: id }, session);
          if (r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? r.error));
        } catch (e) { clear(host, h("p", { class: "error" }, (e as Error).message)); return; }
        void this.paintLenses(host, session, version);
      };
      clear(host, all.length
        ? all.sort((a, b) => Number(adopted.has(b.id)) - Number(adopted.has(a.id))).map((l) =>
            h("div", { class: "menuitem desk-row", title: [l.catches && `Catches: ${l.catches}`, l.not_when && `Not when: ${l.not_when}`].filter(Boolean).join("\n") },
              h("span", { class: "lens-name" }, l.name, h("small", { title: l.source },
                ` · ${l.source.length > 36 ? `${l.source.slice(0, 35)}…` : l.source}`)),
              h("button", { class: "icon-btn pin-toggle", title: adopted.has(l.id) ? "Drop from this thread" : "Adopt for this thread",
                "aria-label": adopted.has(l.id) ? `Drop ${l.name}` : `Adopt ${l.name}`, onclick: () => void toggle(l.id)() },
                adopted.has(l.id) ? "✓" : "+")))
        : h("p", { class: "dim" },
            "No accepted lenses yet — accept one in ",
            h("button", { type: "button", class: "link", onclick: () => this.openStaging() }, "Staging"),
            ", or add a lens pack in ",
            h("button", { type: "button", class: "link", onclick: () => this.openMethods() }, "Settings → Methods & lenses"),
            "."));
    } catch (e) {
      if (version === this.version) clear(host, h("p", { class: "error" }, (e as Error).message));
    }
  }

  private async paintDesk(desk: HTMLElement, project: string,
                          item: (label: string, small: string, action: () => void, cls?: string) => HTMLElement,
                          doc: { path: string; name: string } | null): Promise<void> {
    try {
      const out = await this.api.tool("desk_show", { project });
      if (out.error) throw new Error(String(out.detail ?? out.error));
      const working = (out.working_set ?? []) as { note: string; pinned: boolean; why: string }[];
      const pinned = new Set(working.filter((r) => r.pinned).map((r) => r.note));
      const togglePin = (name: string) => async () => {
        try {
          await this.api.tool(pinned.has(name) ? "desk_unpin" : "desk_pin", { project, note: name });
        } catch { /* best-effort */ }
        void this.paintDesk(desk, project, item, doc);
      };
      clear(desk,
        doc ? item(pinned.has(doc.name) ? `📌 Unpin "${doc.name}"` : `📌 Pin "${doc.name}" to the desk`,
          "", () => void togglePin(doc.name)(), "pin") : null,
        working.length ? working.map((r) => h("div", { class: "menuitem desk-row" },
          h("button", { class: "wl", onclick: () => { this.showMenu(false); void this.open(r.note); } }, r.note),
          h("small", {}, r.why),
          h("button", { class: "icon-btn pin-toggle", title: r.pinned ? "Unpin" : "Pin",
            "aria-label": r.pinned ? `Unpin ${r.note}` : `Pin ${r.note}`, onclick: () => void togglePin(r.note)() },
            r.pinned ? "📌" : "📍")))
          : h("p", { class: "dim" }, "Nothing on the desk yet - open or pin a note."));
    } catch (e) {
      clear(desk, h("p", { class: "error" }, (e as Error).message));
    }
  }

  // -- rename or move ----------------------------------------------------------
  private paintMove(doc: { path: string; name: string }): void {
    const here = doc.path.split("/").slice(0, -1).join("/");
    const name = h("input", { type: "text", id: "lib-mv-name", value: doc.name,
      "aria-label": "New name" }) as HTMLInputElement;
    const folder = h("input", { type: "text", id: "lib-mv-folder", value: here,
      "aria-label": "Folder", placeholder: "the vault's top level" }) as HTMLInputElement;
    const picker = h("div", { class: "picker" });
    const status = h("div", { role: "status" });
    let picking = here;

    const paintPicker = async (): Promise<void> => {
      clear(picker, h("p", { class: "dim" }, "Loading…"));
      try {
        const listing = await this.api.get(`/api/files?dir=${encodeURIComponent(picking)}`);
        const up = listing.dir ? listing.dir.split("/").slice(0, -1).join("/") : null;
        const go = (dir: string) => () => { picking = dir; folder.value = dir; void paintPicker(); };
        clear(picker,
          h("div", { class: "folder-path" }, `/${listing.dir}`),
          up !== null ? h("button", { class: "menuitem dir up", type: "button", onclick: go(up) },
            `↑ ${up ? up.split("/").pop() : "the vault"}`) : null,
          (listing.entries as any[]).filter((e) => e.kind === "dir").map((e) =>
            h("button", { class: "menuitem dir", type: "button", onclick: go(e.path) }, `${e.name}/`)));
      } catch (e) {
        clear(picker, h("p", { class: "error" }, (e as Error).message));
      }
    };

    const submit = async (): Promise<void> => {
      const newName = name.value.trim();
      const newFolder = folder.value.trim().replace(/^\/+|\/+$/g, "");
      if (!newName) {
        clear(status, h("p", { class: "error" }, "Enter a note name."));
        name.focus();
        return;
      }
      const args: Record<string, string> = { name: doc.name };
      if (newName !== doc.name) args.new_name = newName;
      if (newFolder !== here) args.new_folder = newFolder;
      if (!args.new_name && args.new_folder === undefined) {
        clear(status, h("p", { class: "error" }, "Nothing changed: give a new name or a different folder."));
        return;
      }
      clear(status, h("p", { class: "dim" }, "Moving…"));
      try {
        const out = await this.api.tool("note_move", args);
        if (out.error) throw new Error(String(out.detail ?? out.error));
        const moved = String(out.path);
        const movedName = moved.split("/").pop()!.replace(/\.md$/, "");
        const updated = (out.updated_links ?? []) as string[];
        this.recent = this.recent.filter((r) => r.path !== doc.path);
        this.showMenu(false);
        if (movedName !== doc.name) this.onMoved(doc.name, movedName);
        await this.open(moved);
        this.body.querySelector(sel("article.doc"))?.prepend(h("div", { class: "note moved", role: "status" },
          `Moved from ${doc.path}. `,
          updated.length ? h("details", {}, h("summary", {},
            `Updated links in ${updated.length} note${updated.length === 1 ? "" : "s"}.`),
            h("ul", {}, updated.map((p) => h("li", {}, p))))
            : "No other note linked to it."));
      } catch (e) {
        clear(status, h("p", { class: "error" }, (e as Error).message));
      }
    };
    const onEnter = (e: Event) => { if ((e as KeyboardEvent).key === "Enter") void submit(); };
    name.addEventListener("keydown", onEnter);
    folder.addEventListener("keydown", onEnter);

    clear(this.menu, h("div", { class: "move-form" },
      h("h4", {}, "Rename or move"),
      h("label", { class: "f", for: "lib-mv-name" }, "Name"), name,
      h("label", { class: "f", for: "lib-mv-folder" }, "Folder"), folder,
      picker,
      h("div", { class: "row2" },
        h("button", { class: "primary", type: "button", onclick: () => void submit() }, "Move"),
        h("button", { class: "ghost", type: "button", onclick: () => void this.paintMenu() }, "Cancel")),
      status,
      h("p", { class: "note" }, "Every [[link]] to this note by its name is updated to match.")));
    name.focus();
    name.select();
    void paintPicker();
  }
}
