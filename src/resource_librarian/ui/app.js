"use strict";
var Librarian = (() => {
  var __defProp = Object.defineProperty;
  var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
  var __getOwnPropNames = Object.getOwnPropertyNames;
  var __hasOwnProp = Object.prototype.hasOwnProperty;
  var __export = (target, all) => {
    for (var name in all)
      __defProp(target, name, { get: all[name], enumerable: true });
  };
  var __copyProps = (to, from, except, desc) => {
    if (from && typeof from === "object" || typeof from === "function") {
      for (let key of __getOwnPropNames(from))
        if (!__hasOwnProp.call(to, key) && key !== except)
          __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
    }
    return to;
  };
  var __toCommonJS = (mod) => __copyProps(__defProp({}, "__esModule", { value: true }), mod);

  // src/main.ts
  var main_exports = {};
  __export(main_exports, {
    actionOutputs: () => actionOutputs,
    mount: () => mount
  });

  // src/dom.ts
  var OWNED_PREFIX = "lib-";
  function own(token2) {
    return token2.startsWith(OWNED_PREFIX) || token2.startsWith("librarian-") ? token2 : OWNED_PREFIX + token2;
  }
  var liveMounts = /* @__PURE__ */ new Set();
  function claimInstance() {
    let n = 1;
    while (liveMounts.has(n)) n++;
    liveMounts.add(n);
    return { n, id: (base) => n === 1 ? base : `${base}-${n}`, release: () => {
      liveMounts.delete(n);
    } };
  }
  function cls(value) {
    return value.split(/\s+/).filter(Boolean).map(own).join(" ");
  }
  function sel(selector) {
    return selector.replace(/\.(-?[A-Za-z_][\w-]*)/g, (_m, name) => `.${own(name)}`);
  }
  function h(tag, attrs = {}, ...children) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === void 0 || value === false) continue;
      if (key.startsWith("on") && typeof value === "function") {
        el.addEventListener(key.slice(2), value);
      } else if (key === "class") {
        el.className = cls(String(value));
      } else {
        el.setAttribute(key, value === true ? "" : String(value));
      }
    }
    for (const child of children.flat()) {
      if (child === null || child === void 0 || child === false) continue;
      el.append(child instanceof Node ? child : document.createTextNode(child));
    }
    return el;
  }
  var $ = (root, sel2) => root.querySelector(sel2);
  function clear(el, ...children) {
    el.replaceChildren();
    for (const child of children.flat()) {
      if (child === null || child === void 0 || child === false) continue;
      el.append(child instanceof Node ? child : document.createTextNode(child));
    }
    return el;
  }
  function when(iso) {
    const text = String(iso ?? "");
    return text.slice(0, 16).replace("T", " ");
  }

  // src/workflows.ts
  var WORKFLOWS = {
    settings: { does: "Opens Settings: models, providers, permissions, review options and health.", result: "" },
    search: { does: "Moves to Search and puts the cursor in the search box.", result: "" },
    staging: { does: "Opens Staging: sources, folders, lenses, concepts, topics and offerings waiting for your review.", result: "" },
    sessions: { does: "Opens the Sessions menu, to resume, start or branch a thread.", result: "" },
    checkpoints: { does: "Opens Checkpoints: decisions an agent is waiting for you to make.", result: "" },
    intake: {
      does: "Opens the paperclip, to attach a file or link a note to this library.",
      result: "After you ask the librarian to capture it, the source waits in Staging for your review."
    },
    "clear-enrichment-backlog": {
      does: "Fetches each queued reference, drafts a short description of it and stages it for review. Runs in the background; you can cancel it.",
      result: "Every queued source moves to Staging \u2192 Sources, Captured, to review. Nothing joins the library until you accept it."
    },
    "deep-read-staged": {
      does: "Reads the whole text of each captured source, part by part: claims and limits with the pages they come from, and any reasoning stance worth keeping as a lens. Runs in the background; you can cancel it.",
      result: "Each source gets its claims, limits and proposed lenses, ready for review in Staging (Sources and Lenses). Nothing is accepted for you."
    },
    "review-conversation": {
      does: "Takes a bounded snapshot of the recent conversation and suggests sources that would help.",
      result: "A list of suggested sources to consider. It writes nothing to the library."
    },
    "review-due": {
      does: "Finds concepts whose review is due and opens a parked learning session for each (up to five; reviews already open are skipped).",
      result: "Parked sessions appear under Sessions, ready to resume. Nothing is written until you work through them."
    },
    "weekly-review": {
      does: "Reads one pursuit's tasks, what was read and written, and its desk, then drafts a reflection.",
      result: "A drafted weekly reflection for you to read. It is written only if you accept it."
    },
    approved: {
      does: "Runs the batch for sources you approved for ingestion: reads each in full, describes it and stages the result.",
      result: "Approved sources move to Staging \u2192 Sources, Ingested, ready to accept."
    },
    retry: {
      does: "Runs only the reading steps that waited because no model was available, now that models are chosen.",
      result: "Those sources are updated in Staging and leave the list of sources waiting for a model."
    },
    resume: {
      does: "Carries on a batch that failed, was cancelled or was interrupted, from the stage where it stopped. Finished work is not repeated.",
      result: "The batch completes and its sources are updated in Staging."
    },
    stop: {
      does: "Lets the running batch finish its current stage, then stops it.",
      result: "The batch halts cleanly and can be resumed later."
    }
  };
  function workflowHint(id) {
    const info = WORKFLOWS[id];
    return info ? info.result ? `${info.does}
Result: ${info.result}` : info.does : "";
  }

  // src/commands.ts
  var COMMANDS = {
    settings: "Open Settings",
    search: "Focus Search",
    staging: "Open Staging",
    sessions: "Open Sessions",
    checkpoints: "Open Checkpoints",
    intake: "Set up sources for this library",
    "clear-enrichment-backlog": "Process enrichment backlog",
    "deep-read-staged": "Deep-read staged sources",
    "review-conversation": "Suggest sources from this conversation",
    "review-due": "Review due concepts",
    "weekly-review": "Draft weekly pursuit review",
    approved: "Process approved sources",
    retry: "Retry steps waiting for a model",
    resume: "Resume interrupted batch",
    stop: "Stop after current stage"
  };
  function preference(key, fallback = "") {
    try {
      return localStorage.getItem("librarian.ui." + key) ?? fallback;
    } catch {
      return fallback;
    }
  }
  function remember(key, value) {
    localStorage.setItem("librarian.ui." + key, value);
  }
  function shortcutPage(native, open, api, state) {
    const panel = h("div"), status = h("p", { role: "status" });
    const options = Array.from("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789");
    const controls = /* @__PURE__ */ new Map();
    const explain = (id, text, available = true) => {
      const control = controls.get(id);
      control.hint.textContent = text;
      control.button.disabled = !available;
    };
    const row = (id, label) => {
      const binding = h(
        "select",
        { "aria-label": "Shortcut for " + label },
        h("option", { value: "" }, "Unassigned"),
        options.map((key) => h("option", { value: key }, "Alt + Shift + " + key))
      );
      binding.value = preference("key." + id);
      binding.onchange = () => {
        const conflict = binding.value && Object.keys(COMMANDS).find((other) => other !== id && preference("key." + other) === binding.value);
        if (conflict) {
          status.textContent = "Already assigned to " + COMMANDS[conflict];
          binding.value = preference("key." + id);
          return;
        }
        try {
          remember("key." + id, binding.value);
          status.textContent = "Shortcut saved.";
        } catch {
          status.textContent = "Could not save this browser preference.";
          binding.value = preference("key." + id);
        }
      };
      const hint = h("small"), button = h("button", { class: "ghost", onclick: (e) => {
        e.stopPropagation();
        open(id);
      } }, "Open");
      controls.set(id, { hint, button });
      const info = WORKFLOWS[id];
      const what = info ? h(
        "small",
        { class: "cmd-desc" },
        info.does,
        info.result ? h("span", {}, " ", h("strong", {}, "Result: "), info.result) : null
      ) : null;
      return h("div", { class: "settings-role" }, h("div", {}, h("strong", {}, label), what, hint), native ? null : binding, button);
    };
    clear(
      panel,
      h("p", {}, native ? "Assign keys in Obsidian Settings \u2192 Hotkeys. Search for Librarian." : "Shortcuts apply to this browser address. Select Unassigned to clear a binding. Workflow shortcuts open the action for review."),
      status,
      Object.entries(COMMANDS).map(([id, label]) => row(id, label))
    );
    const batchKeys = ["approved", "retry", "resume", "stop"];
    batchKeys.forEach((id) => explain(id, "Checking this library\u2019s queue\u2026", false));
    void api.tool("batch_status", {}).then((b) => {
      if (b.error) throw Error();
      const running = b.status === "running";
      explain("approved", `${b.waiting ?? 0} approved sources waiting.`, !running && b.waiting > 0);
      explain("retry", `${b.waiting_on_model ?? 0} sources waiting for a model.`, !running && b.waiting_on_model > 0);
      const resume = ["failed", "cancelled", "interrupted"].includes(b.status) && b.items?.some((i) => i.status === "processing");
      explain("resume", resume ? "Unfinished run: " + b.run : "No interrupted batch to resume.", !!resume);
      explain("stop", running ? "Active batch: " + b.run : "No batch running.", running);
    }).catch(() => batchKeys.forEach((id) => explain(id, "Queue status unavailable.", false)));
    explain("review-conversation", state.session?.session ? "Conversation: " + state.session.session : "Start a conversation first.", !!state.session?.session);
    explain("weekly-review", "Choose the pursuit in the action panel before starting.");
    void api.tool("understanding_due", {}).then((out) => {
      if (Array.isArray(out.due)) explain("review-due", `${out.due.length} due review tasks. Opens up to five parked sessions and skips existing reviews.`, out.due.length > 0);
    }).catch(() => explain("review-due", "Due count unavailable."));
    for (const [id, status2] of [["deep-read-staged", "staged"], ["clear-enrichment-backlog", "queued"]]) {
      void api.tool("staging_list", { kind: "source", status: status2, limit: 1 }).then((out) => {
        if (typeof out.total === "number") explain(id, `${out.total} sources in the ${status2} queue. Review the action before starting.`);
      }).catch(() => explain(id, "Queue count unavailable."));
    }
    return panel;
  }

  // src/speech.ts
  var NS = "http://www.w3.org/2000/svg";
  function icon(paths, size = 13) {
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", String(size));
    svg.setAttribute("height", String(size));
    svg.setAttribute("aria-hidden", "true");
    for (const [tag, attrs] of paths) {
      const el = document.createElementNS(NS, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
      el.setAttribute("fill", "none");
      el.setAttribute("stroke", "currentColor");
      el.setAttribute("stroke-width", "1.3");
      svg.append(el);
    }
    return svg;
  }
  var speakerIcon = (size = 13) => icon([
    ["path", { d: "M2.5 6h2.3L8 3.2v9.6L4.8 10H2.5z" }],
    ["path", { d: "M10.4 5.6a3.2 3.2 0 0 1 0 4.8" }],
    ["path", { d: "M12.2 3.8a5.8 5.8 0 0 1 0 8.4" }]
  ], size);
  var stopIcon = (size = 13) => icon([
    ["rect", { x: "4", y: "4", width: "8", height: "8", rx: "1" }]
  ], size);
  var runIcon = (size = 13) => icon([["path", { d: "M5 3.2v9.6L12.6 8z" }]], size);
  var Reader = class {
    constructor() {
      this.api = null;
      this.warn = () => void 0;
      this.audio = null;
      this.button = null;
      this.title = "";
      this.run = 0;
    }
    init(api, warn) {
      this.api = api;
      this.warn = warn;
    }
    /** Start reading `source` with `button` showing it; the same button again stops it. */
    async toggle(source, button, size = 13) {
      if (this.button === button) {
        this.stop();
        return;
      }
      this.stop();
      const run = ++this.run;
      this.button = button;
      this.title = button.title;
      button.dataset.readLabel = button.getAttribute("aria-label") ?? this.title;
      button.setAttribute("aria-label", "Stop reading aloud");
      button.setAttribute("aria-pressed", "true");
      button.classList.add(cls("speaking"));
      button.replaceChildren(stopIcon(size));
      try {
        const plan = await this.api.post("/api/tts/plan", source);
        if (run !== this.run) return;
        let next = this.api.post("/api/tts/chunk", { plan: plan.plan, index: 0 });
        for (let i = 0; i < plan.count && run === this.run; i++) {
          const got = await next;
          if (run !== this.run) break;
          if (i + 1 < plan.count) next = this.api.post("/api/tts/chunk", { plan: plan.plan, index: i + 1 });
          button.title = `Reading part ${i + 1} of ${plan.count} - click to stop`;
          await this.play(got.audio, run);
        }
      } catch (e) {
        if (run === this.run) this.warn(`Read aloud: ${e.message}`);
      }
      if (run === this.run) this.reset(size);
    }
    /** Plays one part. A part that cannot play is said, never passed over in silence (a
     *  refused source once made every reading end at once with no sound and no message). */
    play(src, run) {
      return new Promise((resolve, reject) => {
        if (run !== this.run) {
          resolve();
          return;
        }
        const audio = new Audio(src);
        this.audio = audio;
        audio.onended = () => resolve();
        audio.onerror = () => reject(new Error("the audio could not be played in this browser"));
        audio.play().catch((e) => reject(new Error(
          e.name === "NotAllowedError" ? "the browser blocked playback - click the speaker again" : `the audio could not be played (${e.message})`
        )));
      });
    }
    stop() {
      this.run++;
      this.audio?.pause();
      this.audio = null;
      this.reset();
    }
    reset(size = 13) {
      if (this.button) {
        this.button.classList.remove(cls("speaking"));
        this.button.replaceChildren(speakerIcon(size));
        this.button.title = this.title;
        this.button.setAttribute("aria-label", this.button.dataset.readLabel ?? this.title);
        this.button.setAttribute("aria-pressed", "false");
      }
      this.button = null;
    }
  };
  var reader = new Reader();

  // src/api.ts
  var ApiError = class extends Error {
    constructor(status, body) {
      super(String(body.error ?? `HTTP ${status}`));
      this.status = status;
      this.body = body;
    }
  };
  var Api = class {
    constructor(opts) {
      this.opts = opts;
    }
    async request(method, path, body, signal) {
      const response = await fetch(this.opts.base + path, {
        method,
        signal,
        headers: { "Content-Type": "application/json", "X-Librarian-Token": this.opts.token },
        body: body === void 0 ? void 0 : JSON.stringify(body)
      });
      const data = await response.json().catch(() => ({ error: `HTTP ${response.status}` }));
      if (!response.ok) throw new ApiError(response.status, data);
      return data;
    }
    get(path, signal) {
      return this.request("GET", path, void 0, signal);
    }
    post(path, body = {}) {
      return this.request("POST", path, body);
    }
    async downloadOriginal(source, filename) {
      const response = await fetch(
        `${this.opts.base}/api/source-original?source=${encodeURIComponent(source)}`,
        { headers: { "X-Librarian-Token": this.opts.token } }
      );
      if (!response.ok) throw new ApiError(response.status, await response.json().catch(() => ({})));
      const url = URL.createObjectURL(await response.blob());
      const link2 = document.createElement("a");
      link2.href = url;
      link2.download = filename;
      link2.click();
      setTimeout(() => URL.revokeObjectURL(url), 1e3);
    }
    /** The composer's paperclip: raw bytes, not JSON - too large and the wrong shape. */
    async attach(file, dir = "Inbox") {
      const qs = `dir=${encodeURIComponent(dir)}&name=${encodeURIComponent(file.name)}`;
      const response = await fetch(`${this.opts.base}/api/attach?${qs}`, {
        method: "POST",
        headers: { "X-Librarian-Token": this.opts.token },
        body: file
      });
      const data = await response.json().catch(() => ({ error: `HTTP ${response.status}` }));
      if (!response.ok) throw new ApiError(response.status, data);
      return data;
    }
    /** A person's own tool call, at their tier, through the core's registry. */
    tool(name, args = {}, session = "") {
      return this.post(`/api/tool/${encodeURIComponent(name)}`, { arguments: args, session });
    }
    /** The event stream. Reconnects from an epoch-bound sequence cursor. */
    events(cursor, onEvent, onStatus) {
      let last = Number.isInteger(cursor?.last_seq) && (cursor?.last_seq ?? -1) >= 0 ? Number(cursor?.last_seq) : 0;
      let epoch = typeof cursor?.epoch === "string" ? cursor.epoch : "";
      let source = null;
      let closed = false;
      let reconnect = 0;
      const open = () => {
        const url = `${this.opts.base}/api/events?token=${encodeURIComponent(this.opts.token)}&since=${last}&epoch=${encodeURIComponent(epoch)}`;
        source = new EventSource(url);
        source.onopen = () => onStatus(true);
        source.onmessage = () => void 0;
        source.onerror = () => {
          onStatus(false);
          source?.close();
          if (!closed) reconnect = window.setTimeout(open, 1500);
        };
        const handle = (message) => {
          if (typeof message.data !== "string" || !message.data) return;
          let event;
          try {
            event = JSON.parse(message.data);
          } catch {
            return;
          }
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
        for (const type of EVENT_TYPES) source.addEventListener(type, handle);
      };
      open();
      return () => {
        closed = true;
        window.clearTimeout(reconnect);
        source?.close();
      };
    }
  };
  var EVENT_TYPES = [
    "user",
    "text",
    "tool_call",
    "tool_result",
    "turn_done",
    "error",
    "stopped",
    "permission_request",
    "permission_decided",
    "mode_changed",
    "tiers_changed",
    "session_attached",
    "conversation_reset",
    "person_acted",
    "question_asked",
    "question_answered",
    "action_started",
    "action_progress",
    "action_done",
    "action_dismissed",
    "library_switched",
    "reply_reviewed",
    "checkpoint_created",
    "checkpoint_resolved",
    "route_health_changed",
    "workflow_preflight",
    "resync_required",
    "work_changed",
    "work_result",
    "work_integrity",
    "work_reconciled"
  ];

  // src/attach.ts
  function cleanPath(raw) {
    return raw.trim().replace(/^["'`]+|["'`]+$/g, "").trim().replace(/[\\/]+$/, "");
  }
  function browseButton(api, input, status, title = "Choose a folder") {
    const button = h("button", { type: "button", class: "ghost", onclick: async () => {
      button.disabled = true;
      status.textContent = "Waiting for the folder dialog\u2026";
      try {
        const out = await api.post("/api/pick-folder", { title });
        if (out.path) {
          input.value = String(out.path);
          status.textContent = "";
          input.dispatchEvent(new Event("change"));
        } else status.textContent = out.unavailable ? String(out.unavailable) : "";
      } catch (e) {
        status.textContent = e.message;
      } finally {
        button.disabled = false;
      }
    } }, "Browse\u2026");
    return button;
  }
  var AttachPanel = class {
    constructor(pop, api, insert, onFileAttached = () => {
    }, hooks = { pickFile() {
    }, openRegistry() {
    }, workflows: () => [] }) {
      this.pop = pop;
      this.api = api;
      this.insert = insert;
      this.onFileAttached = onFileAttached;
      this.hooks = hooks;
      this.status = h("p", { class: "dim" });
      this.fileInput = h("input", {
        type: "file",
        hidden: true,
        "aria-label": "Choose a file to attach"
      });
      this.fileInput.addEventListener("change", () => void this.chosen());
      document.body.append(this.fileInput);
    }
    /** MF-008: the hidden picker lives on <body>; a remount must not leave it. */
    dispose() {
      this.fileInput.remove();
    }
    /** Called each time the popover opens. */
    render() {
      this.paint();
    }
    async chosen() {
      const file = this.fileInput.files?.[0];
      this.fileInput.value = "";
      if (!file) return;
      clear(this.status, `Attaching ${file.name}\u2026`);
      try {
        const out = await this.api.attach(file);
        const raw = `\`${out.path}\``;
        this.insert(raw);
        this.onFileAttached(file, raw);
        clear(this.status, "");
      } catch (e) {
        clear(this.status, h("span", { class: "error" }, `Could not attach ${file.name}: ${e.message}`));
      }
    }
    item(label, hint, action) {
      return h(
        "button",
        { class: "menuitem", role: "menuitem", onclick: action },
        label,
        hint ? h("small", {}, hint) : null
      );
    }
    /** A path field: paste from Explorer, or choose a folder the library already has attached. */
    async folderForm() {
      const known = this.hooks.folderChoices ? await this.hooks.folderChoices() : [];
      const list2 = h("datalist", { id: "lib-folder-choices" }, known.map((p) => h("option", { value: p })));
      const input = h("input", {
        type: "text",
        list: "lib-folder-choices",
        class: "f",
        "aria-label": "Folder path",
        placeholder: "Full folder path, e.g. C:/Users/you/Documents/Research"
      });
      const warnRow = h("div", { class: "row2", hidden: true });
      let warnedPath = "";
      clear(this.status);
      const insertAndClose = (path) => {
        clear(this.status);
        warnRow.hidden = true;
        this.hooks.addFolder?.(path);
        this.pop.show(false);
      };
      const add = async () => {
        const path = cleanPath(input.value);
        if (!path) {
          warnRow.hidden = true;
          clear(this.status, h("span", { class: "error" }, "Enter or browse for a folder path first."));
          input.focus();
          return;
        }
        if (path !== warnedPath) {
          try {
            const check = await this.api.post("/api/folders/check", { path });
            if (check && check.exists === false) {
              warnedPath = path;
              clear(this.status, h(
                "span",
                { class: "warn" },
                `Folder not found on this computer: ${path}. Check for typos, or add it anyway.`
              ));
              warnRow.hidden = false;
              clear(warnRow, h("button", {
                class: "ghost",
                type: "button",
                onclick: () => insertAndClose(path)
              }, "Add anyway"));
              input.focus();
              return;
            }
          } catch {
          }
        }
        insertAndClose(path);
      };
      input.addEventListener("input", () => {
        warnedPath = "";
        warnRow.hidden = true;
        clear(this.status);
      });
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          void add();
        }
      });
      clear(
        this.pop.el,
        h("h4", {}, "Add a folder"),
        h("p", { class: "note" }, "Browse opens this computer's folder dialog. Or paste a path from Explorer (Shift+right-click, Copy as path)."),
        input,
        list2,
        browseButton(this.api, input, this.status, "Choose a folder to add to the message"),
        this.status,
        warnRow,
        h(
          "div",
          { class: "row2" },
          h("button", { class: "primary", onclick: () => void add() }, "Add to message"),
          h("button", { class: "ghost", onclick: () => {
            clear(this.status);
            this.paint();
          } }, "Back")
        )
      );
      input.focus();
    }
    paint() {
      clear(
        this.pop.el,
        this.item(
          "\u{1F4CE} Attach a file from this computer",
          "Copies it into this library's Inbox and adds its path to your message.",
          () => {
            this.pop.show(false);
            this.fileInput.click();
          }
        ),
        this.item(
          "\u{1F517} Link a note or folder from the library",
          "Opens the library beside the chat: pick a file to add to the chat.",
          () => {
            this.pop.show(false);
            this.hooks.pickFile();
          }
        ),
        this.item(
          "\u{1F4C1} Add a folder by its path",
          "Paste a path from Explorer (Copy as path) or pick one the library knows.",
          () => this.folderForm()
        ),
        this.status,
        this.item(
          "Open skill registry",
          "Skills, \u201C/\u201D commands and where to read about installed plugins.",
          () => {
            this.pop.show(false);
            this.hooks.openRegistry();
          }
        ),
        ...this.hooks.workflows(() => this.paint())
      );
    }
  };

  // src/markdown.ts
  function wikiTarget(inner) {
    const [ref, alias] = inner.split("|");
    const target = ref.split("#")[0].trim();
    const label = (alias ?? target.split("/").pop() ?? target).trim();
    return { target, label: label || target };
  }
  function link(target, label, open) {
    return h("a", {
      class: "wl",
      href: "#",
      title: target,
      onclick: ((e) => {
        e.preventDefault();
        open(target);
      })
    }, label);
  }
  var INLINE = /(`[^`]+`|!?\[\[[^\]]+\]\]|!?\[[^\]]*\]\([^)\s]+\)|\*\*[^*]+\*\*|__[^_]+__|~~[^~]+~~|\*[^*\s][^*]*\*|(?<![\w])_[^_\s][^_]*_(?![\w])|https?:\/\/[^\s<>)\]]+)/g;
  function inline(text, open) {
    const out = document.createDocumentFragment();
    let at = 0;
    for (const match of text.matchAll(INLINE)) {
      const index = match.index ?? 0;
      if (index > at) out.append(text.slice(at, index));
      const raw = match[0];
      if (/^https?:\/\//i.test(raw)) {
        const clean = raw.replace(/[.,;:!?]+$/, "");
        const trail = raw.slice(clean.length);
        out.append(h("a", { href: clean, target: "_blank", rel: "noreferrer noopener" }, clean));
        if (trail) out.append(trail);
      } else {
        out.append(token(raw, open));
      }
      at = index + raw.length;
    }
    if (at < text.length) out.append(text.slice(at));
    return out;
  }
  function token(t, open) {
    if (t.startsWith("`")) return h("code", {}, t.slice(1, -1));
    if (t.startsWith("![[") || t.startsWith("[[")) {
      const { target, label } = wikiTarget(t.replace(/^!/, "").slice(2, -2));
      return link(target, label, open);
    }
    if (t.startsWith("![")) {
      const alt = t.slice(2, t.indexOf("]"));
      return h("span", { class: "dim" }, `[image${alt ? `: ${alt}` : ""}]`);
    }
    if (t.startsWith("[")) {
      const close = t.indexOf("](");
      const label = t.slice(1, close);
      const target = t.slice(close + 2, -1);
      if (/^https?:\/\//i.test(target)) {
        return h("a", { href: target, target: "_blank", rel: "noreferrer noopener" }, inline(label, open));
      }
      if (/^project:[^\s]+$/i.test(target)) return link(decodeURIComponent(target), label || target, open);
      if (/^[a-z][a-z0-9+.-]*:/i.test(target)) return document.createTextNode(label);
      return link(decodeURIComponent(target).replace(/\.md$/i, ""), label || target, open);
    }
    if (t.startsWith("**") || t.startsWith("__")) return h("strong", {}, inline(t.slice(2, -2), open));
    if (t.startsWith("~~")) return h("s", {}, inline(t.slice(2, -2), open));
    if (t.startsWith("*") || t.startsWith("_")) return h("em", {}, inline(t.slice(1, -1), open));
    if (/^https?:\/\//i.test(t)) return h("a", { href: t, target: "_blank", rel: "noreferrer noopener" }, t);
    return document.createTextNode(t);
  }
  function splitFrontmatter(text) {
    const normal = text.replace(/\r/g, "");
    if (!normal.startsWith("---\n")) return { props: [], body: normal };
    const end = normal.indexOf("\n---", 4);
    if (end < 0) return { props: [], body: normal };
    const props = [];
    for (const line of normal.slice(4, end).split("\n")) {
      const item = /^\s*-\s+(.*)$/.exec(line);
      if (item && props.length) {
        const last = props[props.length - 1];
        last[1] = last[1] ? `${last[1]}, ${unquote(item[1])}` : unquote(item[1]);
        continue;
      }
      const kv = /^([A-Za-z0-9_ -]+):\s*(.*)$/.exec(line);
      if (kv) props.push([kv[1].trim(), unquote(kv[2]).replace(/^\[(.*)\]$/, "$1")]);
    }
    const rest = normal.slice(end + 4);
    return { props, body: rest.replace(/^[^\n]*\n/, "") };
  }
  function unquote(v) {
    const t = v.trim();
    return /^(["']).*\1$/.test(t) ? t.slice(1, -1) : t;
  }
  function render(text, open, opts = {}) {
    const out = document.createDocumentFragment();
    let body = text.replace(/\r/g, "");
    if (opts.frontmatter) {
      const split = splitFrontmatter(body);
      body = split.body;
      const nonEmpty = split.props.filter(([, v]) => v.trim() !== "");
      if (nonEmpty.length) {
        out.append(h("table", { class: "props" }, h("tbody", {}, nonEmpty.map(([k, v]) => {
          const isDate = /^\d{4}-\d{2}-\d{2}(?:[T\s].*)?$/.test(v.trim());
          return h("tr", {}, h("th", {}, k), h("td", { class: isDate ? "prop-date" : void 0 }, inline(v, open)));
        }))));
      }
    }
    const lines = body.split("\n");
    let i = 0;
    let para = [];
    const flush = () => {
      if (!para.length) return;
      const p = h("p");
      if (opts.breaks) {
        para.forEach((line, n) => {
          if (n) p.append(h("br"));
          p.append(inline(line, open));
        });
      } else {
        p.append(inline(para.join(" "), open));
      }
      out.append(p);
      para = [];
    };
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) {
        flush();
        i++;
        continue;
      }
      const fence = /^\s*(```|~~~)/.exec(line);
      if (fence) {
        flush();
        const code = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith(fence[1])) code.push(lines[i++]);
        i++;
        out.append(h("pre", {}, h("code", {}, code.join("\n"))));
        continue;
      }
      const heading = /^(#{1,6})\s+(.*)$/.exec(line);
      if (heading) {
        flush();
        out.append(h(`h${Math.min(heading[1].length + 1, 6)}`, {}, inline(heading[2].replace(/\s#+\s*$/, ""), open)));
        i++;
        continue;
      }
      if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
        flush();
        out.append(h("hr"));
        i++;
        continue;
      }
      if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
        flush();
        const rows = [];
        while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(lines[i++]);
        out.append(table(rows, open));
        continue;
      }
      if (/^\s*>/.test(line)) {
        flush();
        const quoted = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) quoted.push(lines[i++].replace(/^\s*>\s?/, ""));
        const callout = /^\[!(\w+)\][+-]?\s*(.*)$/.exec(quoted[0] ?? "");
        if (callout) {
          out.append(h(
            "div",
            { class: `callout callout-${callout[1].toLowerCase()}` },
            h("div", { class: "callout-title" }, inline(callout[2] || callout[1], open)),
            render(quoted.slice(1).join("\n"), open, { breaks: opts.breaks })
          ));
        } else {
          out.append(h("blockquote", {}, render(quoted.join("\n"), open, { breaks: opts.breaks })));
        }
        continue;
      }
      if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) {
        flush();
        const items = [];
        while (i < lines.length && (/^\s*([-*+]|\d+[.)])\s+/.test(lines[i]) || lines[i].trim() && /^\s{2,}\S/.test(lines[i]) && items.length)) items.push(lines[i++]);
        out.append(list(items, open));
        continue;
      }
      para.push(line.trim());
      i++;
    }
    flush();
    return out;
  }
  function cells(row) {
    return row.trim().replace(/^\|/, "").replace(/\|$/, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
  }
  function table(rows, open) {
    const [head, , ...body] = rows;
    return h("div", { class: "table-wrap" }, h(
      "table",
      {},
      h("thead", {}, h("tr", {}, cells(head).map((c) => h("th", {}, inline(c, open))))),
      h("tbody", {}, body.map((r) => h("tr", {}, cells(r).map((c) => h("td", {}, inline(c, open))))))
    ));
  }
  function list(lines, open) {
    const make = (ordered) => h(ordered ? "ol" : "ul");
    const first = /^(\s*)([-*+]|\d+[.)])/.exec(lines[0]);
    const stack = [{ indent: first[1].length, el: make(/\d/.test(first[2])), last: null }];
    for (const line of lines) {
      const m = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/.exec(line);
      if (!m) {
        stack[stack.length - 1].last?.append(" ", inline(line.trim(), open));
        continue;
      }
      const indent = m[1].replace(/\t/g, "    ").length;
      while (stack.length > 1 && indent < stack[stack.length - 1].indent) stack.pop();
      let top = stack[stack.length - 1];
      if (indent > top.indent && top.last) {
        const nested = { indent, el: make(/\d/.test(m[2])), last: null };
        top.last.append(nested.el);
        stack.push(nested);
        top = nested;
      }
      const task = /^\[([ xX])\]\s+(.*)$/.exec(m[3]);
      const li = task ? h("li", { class: "task" }, h("input", { type: "checkbox", disabled: true, checked: task[1] !== " ", "aria-label": task[1] !== " " ? "Completed task" : "Open task" }), " ", inline(task[2], open)) : h("li", {}, inline(m[3], open));
      top.el.append(li);
      top.last = li;
    }
    return stack[0].el;
  }

  // src/chat.ts
  function offeringAsked(q) {
    if (q.kind !== "confirm") return "";
    const named = /staging\/offerings\/([^\s()]+)\.md/.exec(String(q.question ?? ""));
    return named ? named[1] : "";
  }
  function icon2(paths) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", "15");
    svg.setAttribute("height", "15");
    svg.setAttribute("aria-hidden", "true");
    for (const [tag, attrs] of paths) {
      const el = document.createElementNS(ns, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
      el.setAttribute("fill", "none");
      el.setAttribute("stroke", "currentColor");
      el.setAttribute("stroke-width", "1.3");
      svg.append(el);
    }
    return svg;
  }
  var copyIcon = () => icon2([
    ["rect", { x: "3", y: "4.5", width: "8", height: "9.5", rx: "1.3" }],
    ["path", { d: "M6 4.5V3a1.3 1.3 0 0 1 1.3-1.3H12A1.3 1.3 0 0 1 13.3 3v8A1.3 1.3 0 0 1 12 12.3h-1" }]
  ]);
  var retryIcon = () => icon2([
    ["path", { d: "M3 8a5 5 0 1 1 1.7 3.75" }],
    ["path", { d: "M3 11.8V8.1h3.7" }]
  ]);
  var rewindIcon = () => icon2([
    ["path", { d: "M8.5 3 3.3 8l5.2 5" }],
    ["path", { d: "M13 3v10" }]
  ]);
  var branchIcon = () => icon2([
    ["circle", { cx: "3.6", cy: "3.6", r: "1.5" }],
    ["circle", { cx: "3.6", cy: "12.4", r: "1.5" }],
    ["circle", { cx: "12.4", cy: "8", r: "1.5" }],
    ["path", { d: "M5 4.3 10.8 7.5" }],
    ["path", { d: "M5 11.7 10.8 8.5" }]
  ]);
  var PHASE_LABEL = {
    frame: "Frame",
    ingest: "Ingest",
    map: "Map",
    need: "Need",
    search: "Search",
    judge: "Judge",
    synthesise: "Synthesise",
    check_out: "Wrap up",
    check_in: "Check in",
    find: "Find sources",
    plan: "Plan",
    draft: "Draft",
    consolidate: "Consolidate",
    next: "Next steps"
  };
  function humanizePlanText(raw) {
    const text = raw.trim();
    if (!text) return "";
    return text.replace(/update_plan\(\s*fields\s*=\s*\{[^}]*\}\s*\)/gi, "Update the session plan").replace(/update_plan\(\s*\.\.\.\s*\)/gi, "Update the session plan").replace(/\badvance to ([a-z_]+)/gi, (_, p) => `Move to ${PHASE_LABEL[p] ?? p.replace(/_/g, " ")}`).replace(/\b([a-z_]+) is complete:/gi, (_, p) => `${PHASE_LABEL[p] ?? p.replace(/_/g, " ")} is complete:`).replace(/\boffering:[^/\s]+\/claim:(\d+)/gi, "Offering claim $1");
  }
  function providerFailureCopy(event) {
    const category = String(event.failure_category ?? "");
    switch (category) {
      case "local_environment":
        return {
          heading: "The Core could not make its local network connection",
          advice: "This is a Windows or local security-environment issue, not a model-quality result. Check Host status or local network policy, then retry."
        };
      case "credentials":
        return {
          heading: "The selected route rejected its credentials",
          advice: "Check the key and host under Settings \u2192 Providers & keys, then retry."
        };
      case "route_configuration":
        return {
          heading: "The selected route needs attention",
          advice: "Check the host, exact model, and qualification status in the Model Tile, then retry."
        };
      case "provider_rate_limited":
        return {
          heading: "The provider or host is rate limited",
          advice: "Nothing was switched. Retry shortly, or choose another route yourself."
        };
      case "provider_transient":
        return {
          heading: "The provider is temporarily unavailable",
          advice: "Nothing was switched. Retry shortly, or choose another route yourself."
        };
      case "provider_transport":
        return {
          heading: "The Core could not reach the selected host",
          advice: "Check the host URL and network access; this does not assess model quality."
        };
      case "provider_rejected":
        return {
          heading: "The provider rejected this request",
          advice: "Check the selected host and model under Settings \u2192 Providers & keys, then retry."
        };
      default: {
        const slow = /did not answer within|busy|HTTP (429|50[234])/.test(String(event.error));
        return {
          heading: "The selected route could not answer",
          advice: slow ? "Nothing was switched. Retry in a moment, or choose a faster model for slot 1 yourself." : "Check the key and the model under Settings \u2192 Providers & keys, then retry."
        };
      }
    }
  }
  var Chat = class {
    // for Retry, after a failed turn
    constructor(api, hooks) {
      this.api = api;
      this.hooks = hooks;
      this.log = h("div", { class: "log", "aria-live": "polite", role: "log" });
      this.plan = h("aside", { class: "plan", "aria-label": "Plan" });
      this.rail = /* @__PURE__ */ new Map();
      // tool -> lines waiting for a result
      this.cards = /* @__PURE__ */ new Map();
      // permission request id -> card
      this.pendingPermissions = /* @__PURE__ */ new Set();
      this.pendingQuestions = /* @__PURE__ */ new Set();
      this.turnActive = false;
      this.working = null;
      this.outcomeCard = null;
      this.lastUserText = "";
      // MF-010: the inspector is rebuilt on every state update, so its local state
      // is kept by session and requirement across rebuilds.
      this.disclosures = /* @__PURE__ */ new Set();
      this.drafts = /* @__PURE__ */ new Map();
      this.actionStatuses = /* @__PURE__ */ new Map();
      this.skeletonCache = /* @__PURE__ */ new Map();
      this.empty();
    }
    empty() {
      clear(this.log, h(
        "div",
        { class: "hint" },
        "Ask the librarian. It opens a session for anything longer than one search, and the plan ",
        "on the right shows where the thread is."
      ));
    }
    scroll() {
      this.log.scrollTop = this.log.scrollHeight;
    }
    append(el) {
      this.log.querySelector(sel(".hint"))?.remove();
      if (this.working) this.log.insertBefore(el, this.working);
      else this.log.append(el);
      this.scroll();
    }
    /** A message plus its actions - hover-revealed, so the log itself stays
     *  quiet to read. Copy always works; retry only on a message a failed turn
     *  left dangling; rewind and branch only once a message's place in the
     *  resumable log is known (a replayed thread), rewind only where nothing
     *  after it has written to the vault. */
    bubble(role, text, opts = {}) {
      const body = role === "user" ? h("div", { class: "msg user" }, text) : h("div", { class: "msg" }, render(text, this.hooks.openNote, { breaks: true }));
      const copyBtn = h("button", {
        class: "icon-btn",
        title: "Copy",
        "aria-label": "Copy message",
        onclick: () => {
          void navigator.clipboard.writeText(text).then(() => {
            copyBtn.setAttribute("title", "Copied");
            copyBtn.setAttribute("aria-label", "Copied");
            copyBtn.classList.add(cls("copied"));
            window.setTimeout(() => {
              copyBtn.setAttribute("title", "Copy");
              copyBtn.setAttribute("aria-label", "Copy message");
              copyBtn.classList.remove(cls("copied"));
            }, 1500);
          }).catch(() => void 0);
        }
      }, copyIcon());
      const actions = [copyBtn];
      if (role === "assistant") {
        const speak = h("button", {
          class: "icon-btn speak",
          title: "Read aloud",
          "aria-label": "Read aloud",
          onclick: () => void reader.toggle({ text }, speak)
        }, speakerIcon());
        actions.push(speak);
      }
      if (opts.canRetry) {
        actions.push(h("button", {
          class: "icon-btn",
          title: "Retry: send this again",
          "aria-label": "Retry",
          onclick: () => this.hooks.resend(text, true)
        }, retryIcon()));
      }
      if (opts.index !== void 0) {
        const canRewind = opts.index >= (opts.minRewind ?? 0);
        actions.push(h("button", {
          class: "icon-btn",
          disabled: !canRewind,
          title: canRewind ? "Rewind to here: removes this message and everything after it" : "Can't rewind here: something after this message already wrote to the library",
          "aria-label": "Rewind to here",
          onclick: () => {
            if (canRewind && confirm("Remove this message and everything after it? This can't be undone.")) this.hooks.rewind(opts.index);
          }
        }, rewindIcon()));
        if (opts.canBranch) {
          actions.push(h("button", {
            class: "icon-btn",
            title: "Branch: start a new thread from here",
            "aria-label": "Branch from here",
            onclick: () => this.hooks.branch(opts.index)
          }, branchIcon()));
        }
      }
      return h(
        "div",
        { class: `msg-wrap${role === "user" ? " user" : ""}` },
        body,
        h("div", { class: "msg-actions" }, actions)
      );
    }
    /** Clear the chat pane in place when switching libraries without reloading the host window. */
    clearLog() {
      this.rail.clear();
      this.pendingPermissions.clear();
      this.pendingQuestions.clear();
      this.turnActive = false;
      this.setWorking(false);
      this.cards.clear();
      this.outcomeCard = null;
      this.lastUserText = "";
      this.empty();
    }
    /** Append a short status line into the chat log (e.g. after branching a thread). */
    notice(text) {
      this.append(h("div", { class: "tool", role: "status" }, text));
    }
    /** Bounded plain-text snapshot of recent conversation messages for review-conversation. */
    recentSnapshot(maxChars = 1200) {
      const parts = Array.from(this.log.querySelectorAll(sel(".msg"))).slice(-6).map((el) => (el.textContent ?? "").trim()).filter(Boolean);
      const joined = parts.join("\n\n");
      if (joined.length <= maxChars) return joined;
      const slice = joined.slice(-maxChars);
      const boundary = slice.replace(/^\S+\s+/, "").trim();
      return boundary ? `\u2026 ${boundary}` : slice.trim();
    }
    /** After a successful rewind: the thread stays the same one, just shorter. */
    applyRewind(messages, minRewind, canBranch = true) {
      this.replay(messages, minRewind, canBranch);
    }
    /** Reopening a thread: render what was actually said, in order, before the
     *  live stream picks up - the log itself, not the `handle()` event path
     *  (that path also flips `working`/rail state meant for a turn in progress). */
    replay(messages, minRewind = 0, canBranch = true) {
      const wasWorking = this.working !== null;
      this.working = null;
      this.cards.clear();
      clear(this.log);
      messages.forEach((m, i) => {
        const dangling = m.role === "user" && i === messages.length - 1;
        this.log.append(this.bubble(
          m.role === "user" ? "user" : "assistant",
          String(m.text ?? ""),
          { canRetry: dangling, index: i, minRewind, canBranch }
        ));
        if (dangling) this.lastUserText = String(m.text ?? "");
      });
      if (!messages.length) this.empty();
      if (wasWorking) this.setWorking(true);
      this.scroll();
    }
    /** Question numbers start again in every thread, so a card is keyed by its thread too. */
    questionKey(sessionId, id) {
      return `q:${sessionId}:${id}`;
    }
    /** A chat with no session (a plain question, an ingest talk) comes back after a reload: shown only when
     *  the log is still empty, so a live conversation is never overwritten. */
    restoreConversation(messages) {
      if (!messages.length || this.log.querySelector(".lib-msg-wrap, .lib-msg")) return;
      this.replay(messages, 0, false);
    }
    setWorking(on) {
      this.turnActive = on;
      this.syncWorkingIndicator();
    }
    syncWorkingIndicator() {
      const shouldShow = this.turnActive && this.pendingPermissions.size === 0 && this.pendingQuestions.size === 0;
      if (shouldShow && !this.working) {
        this.working = h("div", { class: "working" }, "The librarian is working\u2026");
        this.log.append(this.working);
        this.scroll();
      } else if (!shouldShow && this.working) {
        this.working.remove();
        this.working = null;
      }
    }
    uncertainRun(run) {
      const paused = run.last ?? run;
      const step = paused.step ?? paused.at;
      if (run.status !== "paused" || paused.reason !== "outcome_unknown" || !run.run || !step) return null;
      const card = h("section", { class: "warn" });
      const actions = h("div", { class: "row2" });
      const status = h("p", { role: "status" });
      const resolve = async (choice) => {
        actions.querySelectorAll("button").forEach((button) => {
          button.disabled = true;
        });
        try {
          const current = await this.api.tool("run_status", { run_id: run.run });
          if (current.status !== "paused" || current.last?.step !== step || current.last.reason !== "outcome_unknown" || !current.last.options?.includes(choice)) {
            status.textContent = "The run has changed. Inspect its current status.";
            return;
          }
          const result = await this.api.tool("run_resume", { run_id: run.run, choices: { [step]: choice } });
          if (result.error) throw new Error(String(result.detail ?? result.error));
          status.textContent = `Run ${run.run}: ${result.status}.`;
          const next = this.uncertainRun(result);
          if (next) card.append(next);
        } catch (e) {
          status.textContent = `Check the run status before trying again. ${e.message}`;
        }
      };
      for (const [value, label] of [["applied", "Record step as already applied"], ["retry", "Send this step again"]]) {
        if (paused.options?.includes(value)) actions.append(h("button", { class: "ghost", onclick: () => void resolve(value) }, label));
      }
      card.append(
        h("strong", {}, "Step outcome unknown"),
        h("p", {}, `Run ${run.run} \xB7 Step ${step}. ${paused.detail}`),
        h("p", {}, "Check the destination before deciding. Sending the step again can repeat its effect."),
        actions,
        status
      );
      return card;
    }
    /** A macro waiting for approval showed only a status line in the
     * chat. The person answers it here with the checkpoint's own choices, through the same
     * /api/checkpoints/resolve the Checkpoints menu uses; the Core declares the safe default. */
    checkpointCard(result) {
      const checkpoint = result.checkpoint ?? {};
      const card = h(
        "section",
        { class: "warn checkpoint-inline" },
        h("strong", {}, "Waiting for your approval"),
        h("small", { class: "dim" }, ` \xB7 ${String(checkpoint.id ?? "")}`),
        h("p", {}, String(result.detail ?? checkpoint.scope ?? ""))
      );
      const actions = h("div", { class: "row2" });
      const status = h("p", { role: "status" });
      const buttons = [];
      const resolve = async (choice) => {
        if (buttons.some((b) => b.disabled)) return;
        buttons.forEach((b) => {
          b.disabled = true;
        });
        try {
          await this.api.post("/api/checkpoints/resolve", { id: checkpoint.id, choice });
          status.textContent = choice === "approve" ? "Approved. Ask the librarian to continue, or it carries on at its next step." : "Cancelled. The macro will not run.";
        } catch (e) {
          status.textContent = `Could not record that: ${e.message}`;
          buttons.forEach((b) => {
            b.disabled = false;
          });
        }
      };
      const choices = Array.isArray(checkpoint.choices) ? checkpoint.choices : ["approve", "cancel"];
      for (const choice of choices) {
        buttons.push(h("button", {
          class: choice === checkpoint.default ? "primary" : "ghost",
          onclick: () => void resolve(choice)
        }, choice === "approve" ? "Approve" : choice === "cancel" ? "Cancel" : choice.replace(/_/g, " ")));
      }
      actions.append(...buttons);
      card.append(actions, status);
      return card;
    }
    /** A macro step whose outcome is unknown. A person checks the destination, then
     * answers by the run's recovery handle (its checkpoint and step); Core resumes with
     * the inputs the run's log recorded. The run is looked at again first, so a card that
     * is stale (another tab answered, or a reconnect replayed it) changes nothing. */
    uncertainMacro(result) {
      const action = result.next_action ?? {};
      const handle = result.recovery;
      const card = h(
        "section",
        { class: "warn" },
        h("strong", {}, "Macro step outcome unknown"),
        h("p", {}, `${action.completed_steps ?? 0} steps completed \xB7 ${action.tool ?? handle?.tool ?? ""}`)
      );
      if (!handle?.checkpoint_id) {
        card.append(h("p", {}, String(action.detail ?? "")));
        return card;
      }
      card.append(h("p", {}, "Check the destination before deciding. Sending the step again can repeat its effect."));
      const actions = h("div", { class: "row2" });
      const status = h("p", { role: "status" });
      const buttons = () => Array.from(actions.querySelectorAll("button"));
      const resolve = async (choice) => {
        buttons().forEach((button) => {
          button.disabled = true;
        });
        try {
          const current = await this.api.tool("macro_status", { checkpoint_id: handle.checkpoint_id });
          if (current.status !== "outcome_unknown" || current.step !== handle.step || !(current.options ?? []).includes(choice)) {
            status.textContent = current.status === "completed" ? "This macro run has already completed." : "The run has changed. Look at its current status before deciding.";
            return;
          }
          const out = await this.api.tool(
            "macro_resolve",
            { checkpoint_id: handle.checkpoint_id, step: handle.step, choice }
          );
          if (out.error) throw new Error(String(out.detail ?? out.error));
          status.textContent = out.status === "completed" ? "Recorded. The macro run completed." : out.status === "changed" ? "The run has changed. Look at its current status before deciding." : `The macro run is ${out.status}.${out.next_action?.detail ? ` ${out.next_action.detail}` : ""}`;
          if (out.status === "outcome_unknown" && out.recovery) card.append(this.uncertainMacro(out));
        } catch (e) {
          status.textContent = `Look at the run's status before trying again. ${e.message}`;
          buttons().forEach((button) => {
            button.disabled = false;
          });
        }
      };
      for (const [value, label] of [["applied", "Record step as already applied"], ["retry", "Send this step again"]]) {
        if ((handle.options ?? []).includes(value)) actions.append(h("button", { class: "ghost", onclick: () => void resolve(value) }, label));
      }
      card.append(actions, status);
      return card;
    }
    handle(event) {
      switch (event.type) {
        case "user":
          this.lastUserText = String(event.text ?? "");
          this.append(this.bubble("user", this.lastUserText));
          this.setWorking(true);
          break;
        case "turn_retry":
          this.setWorking(true);
          break;
        case "text": {
          const bubble = this.bubble("assistant", String(event.text ?? ""));
          if (event.reply_id) bubble.dataset.replyId = String(event.reply_id);
          this.append(bubble);
          break;
        }
        case "tool_call": {
          const tool = String(event.tool);
          const write = this.hooks.effectOf(tool) !== "read";
          const args = event.arguments ?? {};
          const target = toolTarget(args);
          const line = h(
            "div",
            { class: `tool${write ? " write" : ""}` },
            h("code", {}, tool),
            target ? h("span", { class: "dim" }, ` (${target})`) : null,
            " \xB7 ",
            h("span", { class: "dim" }, "running")
          );
          if (target) line.dataset.target = target;
          this.rail.set(tool, [...this.rail.get(tool) ?? [], line]);
          this.append(line);
          break;
        }
        case "tool_result": {
          const tool = String(event.tool);
          const effect = this.hooks.effectOf(tool);
          const waiting = this.rail.get(tool) ?? [];
          const line = waiting.shift() ?? h("div", { class: "tool" }, h("code", {}, tool));
          const result = event.result ?? {};
          const summary = summarise(tool, result, this.hooks.openNote, effect);
          const target = line.dataset.target ?? "";
          if (target && summary.textContent === "done") {
            clear(line, h("code", {}, tool), h("span", { class: "dim" }, ` (${target})`), " \xB7 ", summary);
          } else {
            clear(line, h("code", {}, tool), " \xB7 ", summary);
          }
          if (["run_workflow", "run_pipeline", "run_sprint", "run_resume", "run_status"].includes(tool)) {
            const card = this.uncertainRun(result);
            if (card) line.append(card);
          }
          if (result.status === "outcome_unknown" && result.next_action) {
            line.append(this.uncertainMacro(result));
          }
          if (result.status === "awaiting_checkpoint" && result.checkpoint?.id) {
            line.append(this.checkpointCard(result));
          }
          if (result.error) line.classList.add(cls("refused"));
          if (!line.isConnected) this.append(line);
          if (result.session) this.hooks.onSession(result.session);
          const runnable = result.runnable ?? [];
          if (runnable.length) this.append(h(
            "div",
            { class: "note reviewed runnable" },
            "A review challenged these claims with a call that would show them wrong. Nothing has run.",
            h("ul", {}, runnable.map((r) => h(
              "li",
              {},
              `\u201C${r.claim}\u201D \u2014 `,
              h("code", {}, r.input),
              " ",
              this.runButton(r.run_id)
            )))
          ));
          break;
        }
        case "permission_request":
          this.pendingPermissions.add(String(event.id ?? ""));
          this.syncWorkingIndicator();
          this.permission(event);
          break;
        case "permission_decided": {
          const id = String(event.id ?? "");
          this.pendingPermissions.delete(id);
          const card = this.cards.get(id);
          if (card) {
            card.classList.add(cls("done"));
            const row = card.querySelector(sel(".row"));
            if (row) clear(row, h("em", {}, sentence(String(event.reason ?? event.outcome))));
          }
          this.syncWorkingIndicator();
          break;
        }
        case "reply_reviewed": {
          const challenged = event.challenged ?? [];
          const held = Number(event.held ?? 0), unchecked = Number(event.unchecked ?? 0);
          const silent = event.not_extracted ?? [];
          const over = Number(event.over_limit ?? 0);
          if (!held && !challenged.length && !unchecked && !event.status) break;
          const ambiguous = event.ambiguous ?? [];
          const partly = event.partly_checked ?? [];
          const target = event.reply_id ? Array.from(this.log.querySelectorAll("[data-reply-id]")).find((el) => el.dataset.replyId === String(event.reply_id)) : void 0;
          const note = h(
            "div",
            { class: "note reviewed", ...event.reply_id ? { "data-review-of": String(event.reply_id) } : {} },
            event.reply_id && !target ? h("div", { class: "dim small" }, "On an earlier reply:") : null,
            event.status ? `The review could not run (${event.status}).` : `Checked against the notes it cites: ${held} held${unchecked ? `, ${unchecked} unchecked` : ""}${challenged.length ? `, ${challenged.length} challenged` : ""}.`,
            challenged.length ? h("ul", {}, challenged.map((c) => h(
              "li",
              {},
              `\u2691 \u201C${c.claim}\u201D \u2014 `,
              h("span", { class: "dim" }, c.counter_quote ? `${c.reason} [[${c.note}]] says: \u201C${c.counter_quote}\u201D` : `not found in [[${c.note}]]. ${c.reason}`),
              c.run_id ? h(
                "div",
                {},
                "Failing input: ",
                h("code", {}, String(c.input ?? "")),
                " ",
                this.runButton(String(c.run_id))
              ) : null
            ))) : null,
            silent.length ? h("div", { class: "dim small" }, `Nothing it says about ${silent.map((n) => `[[${n}]]`).join(", ")} was picked out to check.`) : null,
            over ? h("div", { class: "dim small" }, `${over} more claim${over === 1 ? " was" : "s were"} past the review limit (the effort setting) and not checked.`) : null,
            ambiguous.length ? h("div", { class: "dim small" }, `Not checked: ${ambiguous.map((n) => `[[${n}]]`).join(", ")} matches more than one note. Link it by its folder to have it checked.`) : null,
            partly.length ? h("ul", { class: "dim small" }, partly.map((p) => h("li", {}, `\u201C${p.claim}\u201D \u2014 ${p.note_path}: ${p.reason}.`))) : null,
            challenged.length ? h("div", { class: "dim small" }, event.late ? "This review finished after a newer turn began, so the librarian will not see these challenges. It is advice, not a verdict." : "The librarian sees these challenges in its next reply. It is advice, not a verdict.") : null
          );
          if (target) target.after(note);
          else this.append(note);
          break;
        }
        case "workflow_preflight": {
          const action = String(event.required_next_action ?? "the required task action");
          this.append(h(
            "div",
            { class: "error" },
            "This thread was paused before another model call because the Core cannot currently offer ",
            h("code", {}, action),
            ". No model was blamed or switched. Repair the workflow surface, then retry. ",
            this.hooks.openModelPicker ? h("button", {
              class: "ghost",
              onclick: () => this.hooks.openModelPicker?.()
            }, "Open model status") : null
          ));
          break;
        }
        case "turn_done":
          this.pendingPermissions.clear();
          this.pendingQuestions.clear();
          this.setWorking(false);
          if (event.stopped === "cancelled") {
            this.append(h("div", { class: "tool" }, "Reply stopped."));
          } else if (event.stopped === "no_progress") {
            this.append(h(
              "div",
              { class: "error" },
              String(event.error ?? "The same step was refused again and again, so this turn stopped. "),
              " Look at the Plan pane for what the thread still needs."
            ));
          } else if (event.stopped === "max_steps") {
            this.append(h(
              "div",
              { class: "error" },
              "Stopped after the step limit for one turn. ",
              "Say \u201Ccontinue\u201D to carry on, or ask for a summary of where it got to."
            ));
          } else if (event.stopped === "time_limit") {
            this.append(h(
              "div",
              { class: "error" },
              "Stopped at the time limit for one reply. ",
              "Say \u201Ccontinue\u201D to carry on, or raise the effort setting for bigger questions."
            ));
          } else if (event.stopped === "provider_error") {
            const copy = providerFailureCopy(event);
            this.append(h(
              "div",
              { class: "error" },
              `${copy.heading}: ${event.error}. `,
              copy.advice,
              " ",
              h(
                "button",
                {
                  class: "icon-btn",
                  title: "Retry: send this again",
                  "aria-label": "Retry",
                  onclick: () => this.hooks.resend(this.lastUserText, true)
                },
                retryIcon()
              ),
              this.hooks.openModelPicker ? h("button", {
                class: "ghost",
                onclick: () => this.hooks.openModelPicker?.()
              }, "Choose another route") : null
            ));
          }
          this.sessionOutcome(event.session ?? null);
          this.hooks.onSession(event.session ?? null);
          break;
        case "error":
          this.pendingPermissions.clear();
          this.pendingQuestions.clear();
          this.setWorking(false);
          if (event.failure_category === "local_environment") {
            this.append(h(
              "div",
              { class: "error" },
              "Local environment issue (not a model result): ",
              String(event.error)
            ));
          } else {
            this.append(h("div", { class: "error" }, String(event.error)));
          }
          break;
        case "conversation_reset":
          this.rail.clear();
          this.pendingPermissions.clear();
          this.pendingQuestions.clear();
          this.setWorking(false);
          this.cards.clear();
          this.empty();
          this.hooks.onSession(null);
          break;
        case "session_attached": {
          const session = event.session ?? null;
          this.replay(
            session?.messages ?? [],
            Number(session?.min_rewind_index ?? 0)
          );
          const label = String(session?.project || session?.question || "previous conversation");
          this.append(h(
            "div",
            { class: "tool", title: String(session?.session ?? "") },
            `continuing the thread \xB7 ${label}`
          ));
          for (const q of session?.questions ?? []) {
            if (q.answer === null || q.answer === void 0) {
              this.questionCard({
                type: "question_asked",
                question_id: q.id,
                question: q.question,
                kind: q.kind,
                options: q.options,
                session: session?.session
              });
            }
          }
          this.hooks.onSession(session);
          break;
        }
        case "question_asked":
          if (this.turnActive && event.question_id) {
            this.pendingQuestions.add(this.questionKey(String(event.session ?? ""), String(event.question_id)));
            this.syncWorkingIndicator();
          }
          this.questionCard(event);
          break;
        case "question_answered": {
          this.pendingQuestions.delete(this.questionKey(String(event.session ?? ""), String(event.question_id ?? "")));
          this.syncWorkingIndicator();
          const card = this.cards.get(this.questionKey(String(event.session ?? ""), String(event.question_id ?? "")));
          if (card && !card.classList.contains(cls("done"))) {
            card.classList.add(cls("done"));
            const row = card.querySelector(sel(".row"));
            if (row) clear(row, h("em", {}, event.answered ? "Answered elsewhere." : "Timed out unanswered."));
          }
          const sessionId = String(event.session ?? "");
          if (sessionId) {
            this.api.tool("session_status", {}, sessionId).then((out) => {
              if (!out.error) this.hooks.onSession(out);
            }).catch(() => void 0);
          }
          break;
        }
      }
    }
    /** The coverage ledger (R13): each asked topic, its brief and verdict, and what was
     *  kept for it - context finds counted apart, since they do not answer it. */
    coverage(session) {
      const ledger = session?.completion?.ledger ?? session?.coverage ?? [];
      if (!ledger.length) return null;
      const mark = {
        covered: "\u2713 covered",
        partial: "\u25D0 partial",
        gap: "\u2717 gap",
        open: "\u25CB open",
        "no brief": "\u25CB no brief yet"
      };
      return h(
        "div",
        { class: "coverage" },
        h("h3", {}, "Coverage"),
        h("ul", {}, ledger.map((r) => h(
          "li",
          {},
          h("strong", {}, String(r.topic)),
          ` \xB7 ${r.brief || "no brief"} \xB7 ${mark[r.verdict] ?? r.verdict}`,
          (r.kept ?? []).length ? h("span", { class: "dim" }, ` \xB7 ${r.kept.length} kept`) : null,
          (r.context ?? []).length ? h("span", { class: "dim" }, ` \xB7 ${r.context.length} context only`) : null
        )))
      );
    }
    /** R7 (2026-12-09): this thread's and the library's model spend, read only from
     *  /api/budget (the usage rows tagged with this session), never from call counts. */
    spendBadge(session) {
      const id = String(session?.session ?? "");
      if (!id) return null;
      const badge = h("p", { class: "dim spend-badge", "data-session": id }, "Spend: checking\u2026");
      const money = (n) => typeof n === "number" ? `$${n.toFixed(4)}` : "?";
      this.api.get(`/api/budget?session=${encodeURIComponent(id)}`).then((out) => {
        const mine = out?.session ?? {};
        const unpriced = Number(mine.unpriced_calls ?? 0);
        const ceiling = typeof out?.ceiling_usd === "number" ? ` of ${money(out.ceiling_usd)}` : "";
        badge.textContent = `This thread: ${money(mine.spent_usd)} over ${Number(mine.calls ?? 0)} model calls` + (unpriced ? ` (${unpriced} unpriced)` : "") + ` \xB7 Library: ${money(out?.committed_usd)}${ceiling}`;
        badge.title = "Model spend recorded for this thread's session, and the library's committed spend (spent, reserved and unknown-outcome liability) against its ceiling.";
      }).catch(() => {
        badge.textContent = "Spend: unavailable";
      });
      return badge;
    }
    /** R11: a spent budget with the phase unfinished is the person's to extend. */
    extendBudget(session) {
      if (!session?.budget_spent || session.status !== "open") return null;
      return h("button", {
        class: "ghost",
        title: "Give this phase ten more calls",
        onclick: async (e) => {
          e.currentTarget.disabled = true;
          try {
            const out = await this.api.tool("extend_budget", { add: 10 }, String(session.session ?? ""));
            if (out.error) throw new Error(String(out.detail ?? out.error));
            if (out.session) this.hooks.onSession(out.session);
          } catch (err) {
            this.append(h("div", { class: "error" }, `Could not extend the budget: ${err.message}`));
          }
        }
      }, "Extend budget (+10 calls)");
    }
    sessionOutcome(session) {
      if (!session) return;
      this.outcomeCard?.remove();
      if (session.status === "closed") {
        this.outcomeCard = h(
          "div",
          { class: "session-outcome closed", role: "status" },
          h("strong", {}, "Thread closed"),
          session.summary ? h("div", {}, String(session.summary)) : null,
          session.gaps ? h("div", { class: "dim" }, `Gaps: ${session.gaps}`) : null,
          this.coverage(session)
        );
        this.append(this.outcomeCard);
        return;
      }
      const openItems = session.open_items ?? [];
      const parked = session.status === "parked";
      this.outcomeCard = h(
        "div",
        { class: "session-outcome open", role: "status" },
        h("strong", {}, `${parked ? "Thread parked" : "Thread still open"} \xB7 ${String(session.phase ?? "work in progress")}`),
        openItems.length ? h("ul", {}, openItems.slice(0, 5).map((item) => h("li", {}, item))) : null,
        session.next ? h("p", {}, String(session.next)) : null,
        this.coverage(session),
        this.extendBudget(session),
        parked ? h("p", { class: "dim" }, "Reopen this thread from Sessions to continue.") : h("button", { class: "ghost", onclick: () => this.hooks.continueSession() }, "Continue from next step")
      );
      this.append(this.outcomeCard);
    }
    /** UX-01: the Core projects this from the audited Session ledger. The UI
     * explains and acts on that projection; it never derives closure state. */
    predicateInspector(session) {
      if (!session) return null;
      const view = session?.predicate_inspector;
      if (!view) return null;
      const requirements = inspectorRequirements(view);
      const invalid = String(view.invalid || "");
      const halted = invalid || String(view.legacy || "");
      if (!requirements.length && !halted) return null;
      const actionable = view.actionable !== false && session.status !== "closed" && !halted;
      const edits = Array.isArray(session.audit?.external_edits) ? session.audit.external_edits : [];
      return h(
        "section",
        { class: "predicate-inspector", "aria-label": "Requirement predicates" },
        h("h3", {}, "Requirements"),
        h(
          "p",
          { class: "dim inspector-scope" },
          "Checks support only the exact predicate shown. Person acceptance is a separate judgment; it is not verification."
        ),
        halted ? h(
          "div",
          { class: "inspector-halted", role: "status" },
          h(
            "p",
            { class: "warn-text" },
            `This audit history is ${invalid ? "invalid" : "legacy"} and is read-only: ${halted}`
          ),
          h("p", { class: "dim" }, "It stays as it is. New audited work starts in a separate thread."),
          this.hooks.newThread ? h("button", { class: "ghost", onclick: () => this.hooks.newThread?.() }, "Start a new thread") : null
        ) : null,
        !requirements.length ? h("p", { class: "dim" }, "This history records no requirements.") : null,
        edits.length ? changedFiles(edits) : null,
        requirements.map((requirement) => {
          const rid = String(requirement.id ?? requirement.requirement_id ?? "Requirement");
          const closure = String(requirement.closure ?? "");
          const status = String(requirement.status ?? "open");
          const predicates = predicateRows(requirement.predicates, rid);
          const artifacts = namedRows(requirement.artifacts, "id");
          const actionStatus = h("div", { class: "inspector-action-status", role: "status" });
          const statusKey = this.inspectorKey(session, "status", rid);
          this.renderActionStatus(statusKey, actionStatus);
          return h(
            "div",
            { class: `requirement-card status-${safeClass(status)}` },
            h(
              "div",
              { class: "requirement-heading" },
              h("strong", {}, rid),
              h("span", { class: `inspector-state state-${safeClass(status)}` }, statusLabel(status))
            ),
            requirement.text ? h("p", {}, String(requirement.text)) : null,
            h(
              "p",
              { class: "dim inspector-meta" },
              closure ? `${closureLabel(closure)} \xB7 ` : "",
              `revision ${String(requirement.revision ?? 1)}`
            ),
            requirement.stop ? stopReasonView(requirement.stop) : null,
            predicates.map((predicate) => this.predicateRow(predicate, rid)),
            actionable && (status === "blocked" || status === "failed") ? this.reviseForm(session, requirement, actionStatus) : null,
            !actionable ? null : this.inspectorActions(session, rid, closure, artifacts, actionStatus, statusKey),
            actionStatus
          );
        }),
        actionable && session.purpose === "audited" ? this.skeletonView(session) : null
      );
    }
    inspectorKey(session, kind, requirement, artifact = "") {
      return [String(session?.session ?? ""), kind, requirement, artifact].join(":");
    }
    renderActionStatus(key, status) {
      const saved = this.actionStatuses.get(key);
      if (!saved) return;
      if (saved.kind === "updating") clear(status, h("span", { class: "dim" }, "Updating\u2026"));
      else if (saved.kind === "refused") clear(status, refusalView(saved.value));
      else clear(status, h("span", { class: "error" }, String(saved.value ?? "The action failed.")));
    }
    disclosure(key, summary, ...body) {
      return h("details", {
        class: "inspector-disclosure",
        open: this.disclosures.has(key),
        ontoggle: (e) => {
          if (e.currentTarget.open) this.disclosures.add(key);
          else this.disclosures.delete(key);
        }
      }, h("summary", {}, summary), ...body);
    }
    /** MF-010: a blocked or failed requirement reopens by revision. Only its
     *  wording changes here: the predicates, the closure and every verifier the
     *  person named, with its parameters, are sent back exactly as projected. */
    reviseForm(session, requirement, status) {
      const rid = String(requirement.id ?? "");
      const draftKey = this.inspectorKey(session, "revise", rid);
      const statusKey = this.inspectorKey(session, "status", rid);
      const original = String(requirement.text ?? "");
      const predicates = Array.isArray(requirement.predicates) ? requirement.predicates : [];
      const verifiers = {};
      for (const p of predicates) {
        if (p?.verifier?.id) verifiers[String(p.text)] = { verifier: String(p.verifier.id), params: { ...p.subject ?? {} } };
      }
      const text = h("textarea", { class: "f short", "aria-label": `Revised wording for ${rid}` });
      text.value = this.drafts.get(draftKey) ?? original;
      const save = h("button", { class: "ghost" }, "Revise and reopen");
      const sync = () => {
        save.disabled = !text.value.trim() || text.value.trim() === original.trim();
      };
      text.oninput = () => {
        this.drafts.set(draftKey, text.value);
        sync();
      };
      sync();
      save.onclick = () => {
        void this.inspectorAction(session, "set_requirement", {
          requirement_id: rid,
          text: text.value.trim(),
          closure: String(requirement.closure ?? "authoritative"),
          predicates: predicates.map((p) => String(p.text)),
          verifiers
        }, save, status, statusKey, [draftKey]);
      };
      return this.disclosure(
        this.inspectorKey(session, "disclosure", `revise:${rid}`),
        "Revise the wording and reopen",
        h("p", { class: "dim" }, "Only the wording changes. The predicates and the verifiers you named, with their parameters, are kept exactly. A revision reopens the requirement and makes earlier results stale."),
        text,
        h("div", { class: "inspector-action-row" }, save)
      );
    }
    /** MF-010: the contract skeleton, read only when the person opens it. */
    skeletonView(session) {
      const sessionId = String(session?.session ?? "");
      const body = h("div", { class: "inspector-skeleton" }, h("p", { class: "dim" }, "Loading\u2026"));
      const load = async () => {
        let pending;
        try {
          pending = this.skeletonCache.get(sessionId);
          if (!pending) {
            pending = this.api.get("/api/session/skeleton");
            this.skeletonCache.set(sessionId, pending);
          }
          const out = await pending;
          clear(body, out.skeleton ? h("pre", { class: "checkpoint-evidence" }, JSON.stringify(out.skeleton, null, 2)) : h("p", { class: "dim" }, `No skeleton: ${String(out.reason ?? "none is being prepared")}.`));
        } catch (e) {
          if (pending && this.skeletonCache.get(sessionId) === pending) this.skeletonCache.delete(sessionId);
          clear(body, h("p", { class: "error" }, e.message));
        }
      };
      const view = this.disclosure(this.inspectorKey(session, "disclosure", "skeleton"), "Contract skeleton", h(
        "p",
        { class: "dim" },
        "admit_contract's arguments built from your bindings alone. A predicate with no verifier you named is listed under needs, never guessed."
      ), body);
      view.addEventListener("toggle", () => {
        if (view.open) void load();
      });
      if (view.open) void load();
      return view;
    }
    predicateRow(predicate, requirementId) {
      const result = predicate.latest_result ?? predicate.result ?? {};
      const id = String(predicate.id ?? predicate.predicate_id ?? `${requirementId}.?`);
      const text = String(predicate.text ?? predicate.predicate ?? predicate.statement ?? "Unnamed predicate");
      const outcome = String(predicate.outcome ?? predicate.status ?? result.outcome ?? "not_checked");
      const stale = Boolean(predicate.stale ?? result.stale);
      const verifier = predicate.verifier ?? predicate.authority ?? {};
      const verifierId = typeof verifier === "string" ? verifier : String(verifier.id ?? verifier.verifier ?? predicate.verifier_id ?? "");
      const verifierKind = typeof verifier === "string" ? String(predicate.verifier_kind ?? "") : String(verifier.kind ?? predicate.verifier_kind ?? "");
      const strength = String(result.strength ?? predicate.strength ?? (typeof verifier === "string" ? "" : verifier.max_strength ?? ""));
      const rawDecision = predicate.decision_path ?? predicate.decision?.path ?? predicate.decision ?? "";
      const decision = typeof rawDecision === "string" ? rawDecision : "";
      const subject = predicate.bound_subject ?? predicate.subject ?? predicate.binding ?? (typeof verifier === "string" ? {} : verifier.params ?? {});
      const missing = predicate.missing_subject_keys ?? predicate.missing_bindings ?? subject.missing ?? [];
      const mismatches = predicate.subject_mismatches;
      const subjectValues = Object.entries(subject).filter(([key, value]) => key !== "missing" && key !== "bound" && value !== void 0 && value !== null && value !== "");
      const exactStatement = String(result.statement ?? predicate.result_statement ?? predicate.established_statement ?? "");
      const artifacts = namedRows(result.artifacts, "id");
      const open = stale || !["pass", "verified", "human_accepted"].includes(outcome);
      return h(
        "details",
        { class: `predicate-row outcome-${safeClass(stale ? "stale" : outcome)}`, open },
        h(
          "summary",
          {},
          h("code", {}, id),
          h("span", {}, text),
          h(
            "span",
            { class: `inspector-state state-${safeClass(stale ? "stale" : outcome)}` },
            stale ? "stale" : statusLabel(outcome)
          )
        ),
        h(
          "div",
          { class: "predicate-detail" },
          h("p", {}, h("strong", {}, "Decision path: "), decisionLabel(decision)),
          verifierId ? h(
            "p",
            {},
            h("strong", {}, "Check: "),
            verifierId,
            verifierKind ? ` \xB7 ${verifierKind}` : "",
            strength ? ` \xB7 ${strength}` : ""
          ) : h("p", { class: "dim" }, "No check has been named for this predicate."),
          subjectValues.length ? h(
            "p",
            {},
            h("strong", {}, "Bound subject: "),
            subjectValues.map(([key, value]) => `${key} = ${displayValue(value)}`).join(" \xB7 ")
          ) : h("p", { class: "dim" }, "No subject is bound."),
          Array.isArray(missing) && missing.length ? h(
            "p",
            { class: "warn-text" },
            `Missing subject binding: ${missing.map(String).join(", ")}. A pass can be partial, but cannot verify this predicate.`
          ) : null,
          Array.isArray(mismatches) && mismatches.length ? h(
            "p",
            { class: "warn-text" },
            `The latest check does not match the bound subject: ${mismatches.map(String).join(", ")}. It cannot verify this predicate.`
          ) : null,
          exactStatement ? h("p", {}, h("strong", {}, "Established statement: "), exactStatement) : h("p", { class: "dim" }, "No current check statement."),
          result.id ? h("p", { class: "dim" }, `Result ${String(result.id)}${result.epoch !== void 0 ? ` \xB7 epoch ${String(result.epoch)}` : ""}${artifacts.length ? ` \xB7 artifacts ${artifacts.map((artifact) => String(artifact.id ?? artifact.artifact ?? "?")).join(", ")}` : ""}`) : null,
          stale ? h("p", { class: "warn-text" }, String(predicate.stale_reason ?? result.stale_reason ?? "This result belongs to an earlier session state and is not current evidence.")) : null
        )
      );
    }
    inspectorActions(session, requirement, closure, artifacts, status, statusKey) {
      const evidenceKey = this.inspectorKey(session, "evidence", requirement);
      const evidence = h("input", {
        type: "text",
        "aria-label": `Evidence needed for ${requirement}`,
        placeholder: "Evidence or check needed"
      });
      evidence.value = this.drafts.get(evidenceKey) ?? "";
      const updating = this.actionStatuses.get(statusKey)?.kind === "updating";
      const request = h("button", { class: "ghost", disabled: updating || !evidence.value.trim() }, "Request evidence");
      evidence.oninput = () => {
        this.drafts.set(evidenceKey, evidence.value);
        request.disabled = !evidence.value.trim();
      };
      request.onclick = () => {
        const what = evidence.value.trim();
        if (what) void this.inspectorAction(
          session,
          "request_evidence",
          { requirement, what },
          request,
          status,
          statusKey,
          [evidenceKey]
        );
      };
      const rows = [h("div", { class: "inspector-action-row" }, evidence, request)];
      for (const artifact of artifacts) {
        const id = String(artifact.id ?? artifact.artifact ?? "");
        if (!id) continue;
        const reasonKey = this.inspectorKey(session, "reject", requirement, id);
        const reason = h("input", {
          type: "text",
          "aria-label": `Reason for rejecting ${id}`,
          placeholder: "Reason if rejecting"
        });
        reason.value = this.drafts.get(reasonKey) ?? "";
        const accept = h("button", { class: "ghost", disabled: updating }, "Accept");
        const reject = h("button", { class: "ghost", disabled: updating || !reason.value.trim() }, "Reject");
        reason.oninput = () => {
          this.drafts.set(reasonKey, reason.value);
          reject.disabled = !reason.value.trim();
        };
        accept.onclick = () => void this.inspectorAction(
          session,
          "accept_artifact",
          { requirement, artifact: id },
          accept,
          status,
          statusKey
        );
        reject.onclick = () => {
          const why = reason.value.trim();
          if (why) void this.inspectorAction(
            session,
            "reject_artifact",
            { requirement, artifact: id, reason: why },
            reject,
            status,
            statusKey,
            [reasonKey]
          );
        };
        rows.push(h(
          "div",
          { class: "inspector-artifact" },
          h(
            "div",
            {},
            h("strong", {}, id),
            artifact.path ? " \xB7 " : "",
            artifact.path ? link(String(artifact.path), pathName(String(artifact.path)), this.hooks.openNote) : null
          ),
          h("p", { class: "dim" }, closure === "human_judgment" ? "Accept records your judgment about this exact artifact; it does not turn it into verified evidence." : "Accept records your judgment separately from Core verification."),
          h("div", { class: "inspector-action-row" }, accept, reason, reject)
        ));
      }
      return h("div", { class: "inspector-actions" }, rows);
    }
    async inspectorAction(session, tool, args, button, status, statusKey, clearDraftKeys = []) {
      button.disabled = true;
      this.actionStatuses.set(statusKey, { kind: "updating" });
      clear(status, h("span", { class: "dim" }, "Updating\u2026"));
      try {
        const sessionId = String(session?.session ?? "");
        const out = await this.api.tool(tool, args, sessionId);
        if (out.error || out.refused) {
          button.disabled = false;
          this.actionStatuses.set(statusKey, { kind: "refused", value: out });
          clear(status, refusalView(out));
          return;
        }
        const fresh = await this.api.tool("session_status", {}, sessionId);
        if (fresh.error || fresh.refused) throw new Error(String(fresh.detail ?? fresh.refused ?? fresh.error));
        this.actionStatuses.delete(statusKey);
        for (const key of clearDraftKeys) this.drafts.delete(key);
        this.skeletonCache.delete(sessionId);
        this.hooks.onSession(fresh);
      } catch (error) {
        button.disabled = false;
        this.actionStatuses.set(statusKey, { kind: "error", value: error.message });
        clear(status, h("span", { class: "error" }, error.message));
      }
    }
    /** G3: a person's "Run it" - one function call in a Docker sandbox with no network.
     *  MF-027c: Docker is checked first, and while it is unavailable the button says why and
     *  sends nothing. A verdict replaces the button only when the run left execution evidence. */
    runButton(runId) {
      const out = h("span", { class: "run-claim" });
      const why = h("span", { class: "dim small" });
      const button = h("button", {
        class: "ghost",
        title: "Runs this one call in a Docker container with no network and the repository read-only. Needs Docker Desktop running.",
        onclick: async () => {
          button.disabled = true;
          if (!await ready(true)) return;
          clear(out, h("span", { class: "dim" }, "running in the sandbox\u2026"));
          try {
            const r = await this.api.post("/api/claims/run", { id: runId });
            if (r.error) clear(out, h("span", { class: "error" }, String(r.detail ?? r.error)));
            else if (!r.evidence) clear(out, h("span", { class: "error" }, "The run left no evidence, so there is no verdict to show."));
            else clear(out, h("strong", {}, String(r.verdict).replace(/_/g, " ")), ` \u2014 ${r.detail} (${r.version})`);
          } catch (e) {
            clear(out, h("span", { class: "error" }, e.message));
          }
        }
      }, "Run it");
      const again = h("button", { class: "ghost", hidden: true, onclick: () => void ready(true) }, "Check again");
      const ready = async (fresh) => {
        let check;
        try {
          check = await this.api.get(`/api/claims/preflight${fresh ? "?fresh=1" : ""}`);
        } catch (e) {
          check = { available: false, detail: e.message };
        }
        const ok = check.available === true;
        button.disabled = !ok;
        again.hidden = ok;
        why.textContent = ok ? "" : ` Docker is not available: ${String(check.detail ?? "no answer")}`;
        return ok;
      };
      clear(out, button, why, again);
      void ready(false);
      return out;
    }
    permission(event) {
      const existing = this.cards.get(String(event.id));
      if (existing && existing.isConnected) return;
      const args = event.arguments ?? {};
      const preview = event.preview ?? null;
      const changed = preview && (preview.path || preview.diff) ? preview : null;
      const detail = changed ? `${changed.path ?? ""}` : null;
      const review = preview?.publication_review ? h("div", { class: "dim" }, String(preview.publication_review)) : null;
      const argLines = !changed && event.tool !== "sandbox_output" && Object.keys(args).length ? h(
        "pre",
        { class: "args", style: "max-height:14em;overflow:auto;white-space:pre-wrap;margin:.3em 0" },
        Object.entries(args).map(([k, v]) => `${k}: ${v}`).join("\n")
      ) : null;
      const diff = preview?.diff ? h("pre", { class: "diff" }, String(preview.diff).split("\n").map((line) => h("span", { class: line.startsWith("+") && !line.startsWith("+++") ? "add" : line.startsWith("-") && !line.startsWith("---") ? "del" : "" }, line + "\n"))) : null;
      const answer = (value) => async () => {
        try {
          await this.api.post("/api/permission", { id: event.id, answer: value });
        } catch (e) {
          this.append(h("div", { class: "error" }, `Could not answer: ${e.message}`));
        }
      };
      const actionLabel = String(event.action_label || (event.effect === "read" ? "run" : "write"));
      const card = h(
        "div",
        { class: "perm", role: "group", "aria-label": "Permission needed" },
        h("strong", {}, "Permission needed"),
        " \xB7 ",
        h("code", {}, String(event.tool)),
        ` wants to ${actionLabel}`,
        event.tool === "sandbox_output" ? h(
          "div",
          {},
          h("strong", {}, "Keep the files this run writes?"),
          h("p", {}, "Destination: ", String(args.writes_to ?? "unreported")),
          h("p", {}, "During execution: ", String(args.while_running ?? "unreported")),
          h("p", {}, "After execution: ", String(args.after_the_run ?? "unreported"))
        ) : detail ? h("div", { class: "dim" }, detail) : argLines,
        diff,
        review,
        event.always_ask ? h("div", { class: "dim" }, "Asked before every change: allowing it applies this one only.") : null,
        h(
          "div",
          { class: "row" },
          h("button", { onclick: answer("allow_once") }, event.always_ask ? "Apply this change" : "Allow once"),
          // With no session open there is no session to allow it for: the grant lasts until Librarian stops.
          event.always_ask ? null : h(
            "button",
            { onclick: answer("allow_session") },
            event.session ? "Allow for this session" : "Allow until Librarian stops"
          ),
          h("button", { onclick: answer("deny") }, "Deny")
        )
      );
      this.cards.set(String(event.id), card);
      this.append(card);
      card.querySelector("button")?.focus();
    }
    /** A question the session asked (`ask_user` / a phase's own required field,
     *  e.g. BRIEF_REQUIRED) - the same blocking handshake as a permission
     *  request (`Waiters` in tools/sessions.py mirrors `Broker.check()`), so it
     *  gets the same treatment: a card right here, impossible to miss, instead
     *  of a silent wait only the Plan panel showed. Answering it wakes the
     *  turn's own blocked call directly. */
    questionCard(event) {
      const id = String(event.question_id ?? "");
      const sessionId = String(event.session ?? "");
      if (!id || this.cards.has(this.questionKey(sessionId, id))) return;
      const options = event.options ?? null;
      const row = h("div", { class: "row" });
      const send = async (value) => {
        if (!value.trim()) return;
        clear(row, h("em", {}, "Answering\u2026"));
        try {
          const out = await this.api.tool("answer", { question_id: id, answer: value }, sessionId);
          if (out.error) throw new Error(String(out.detail ?? out.error));
          clear(row, h("em", {}, out.resumed ? `Answered: \u201C${value}\u201D` : `Answered: \u201C${value}\u201D - carrying the thread on.`));
          card.classList.add(cls("done"));
          if (out.session) this.hooks.onSession(out.session);
          if (!out.resumed) this.hooks.resend("Carry on from my answer.");
        } catch (e) {
          clear(
            row,
            h("div", { class: "error" }, e.message),
            h("button", { onclick: () => void send(value) }, "Retry")
          );
        }
      };
      if (options && options.length) {
        row.append(...options.map((o) => h("button", { onclick: () => void send(o) }, o)));
      } else {
        const input = h("input", {
          type: "text",
          "aria-label": String(event.question ?? ""),
          placeholder: "Your answer"
        });
        input.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            void send(input.value);
          }
        });
        row.append(input, h("button", { onclick: () => void send(input.value) }, "Answer"));
      }
      const offering = offeringAsked(event);
      if (offering && this.hooks.openOffering) {
        row.append(h("button", { class: "ghost", onclick: () => this.hooks.openOffering(offering) }, "Read the draft"));
      }
      const card = h(
        "div",
        { class: "perm", role: "group", "aria-label": "Question" },
        h("strong", {}, "The librarian is asking"),
        " \xB7 ",
        h("span", { class: "dim" }, String(event.kind ?? "clarify")),
        h("div", {}, String(event.question ?? "")),
        row
      );
      this.cards.set(this.questionKey(sessionId, id), card);
      this.append(card);
      card.querySelector("input, button")?.focus();
    }
    // -- the plan -----------------------------------------------------------
    renderPlan(session) {
      if (!session) {
        clear(
          this.plan,
          h("p", { class: "dim" }, "No thread yet. Sessions \u25BE picks one up; the librarian opens one when it needs to.")
        );
        return;
      }
      const phases = session.phases ?? [];
      const current = phases.indexOf(session.phase);
      const questions = (session.questions ?? []).filter((q) => q.answer === null || q.answer === void 0);
      const libraryItems = session.library_items ?? [];
      const libraryCounts = session.library_item_counts ?? libraryItems.reduce((counts, item) => {
        counts[item.status] = (counts[item.status] ?? 0) + 1;
        return counts;
      }, {});
      const libraryItemCount = Number(session.library_item_count ?? libraryItems.length);
      clear(
        this.plan,
        h("h3", {}, "Phases"),
        h("ul", {}, phases.map((p, i) => h(
          "li",
          { class: i > current ? "dim" : "" },
          `${i < current ? "\u2611" : i === current ? "\u25D0" : "\u25CB"} ${PHASE_LABEL[p] ?? p}`,
          i === current && session.budget_left !== void 0 ? h("span", { class: "dim" }, ` \xB7 ${session.budget_left} calls left`) : null
        ))),
        this.extendBudget(session),
        this.spendBadge(session),
        questions.length ? h("h3", {}, "Waiting for you") : null,
        questions.map((q) => this.question(session, q)),
        (() => {
          const nextRaw = String(session.next ?? "");
          const nextText = humanizePlanText(nextRaw);
          const openItems = (session.open_items ?? []).filter((t) => {
            const norm = humanizePlanText(t).trim().toLowerCase();
            return norm && norm !== nextText.trim().toLowerCase() && t.trim().toLowerCase() !== nextRaw.trim().toLowerCase();
          });
          return [
            nextText ? h("h3", {}, "Next") : null,
            nextText ? h("p", { title: nextRaw !== nextText ? nextRaw : void 0 }, nextText) : null,
            openItems.length ? h("h3", {}, "Open") : null,
            openItems.length ? h("ul", {}, openItems.map((t) => {
              const ht = humanizePlanText(t);
              return h("li", { title: ht !== t ? t : void 0 }, ht);
            })) : null
          ];
        })(),
        this.predicateInspector(session),
        this.coverage(session),
        Object.keys(session.briefs ?? {}).length ? h("h3", {}, "Briefs") : null,
        Object.entries(session.briefs ?? {}).map(([id, b]) => h("p", {}, h("strong", {}, id), ` ${b.need ?? ""}`, b.status === "closed" ? h("span", { class: "dim" }, " \xB7 closed") : null)),
        libraryItemCount ? h("h3", {}, `Library sources \xB7 ${libraryItemCount}`) : null,
        libraryItemCount ? h("p", { class: "dim" }, Object.entries(libraryCounts).map(([status, count]) => `${count} ${status}`).join(" \xB7 ")) : null,
        libraryItems.length ? h("ul", {}, libraryItems.slice(-12).map((item) => h(
          "li",
          {},
          item.path ? link(item.path, String(item.source ?? item.path), this.hooks.openNote) : String(item.source ?? item.id),
          ` \xB7 ${item.status}`
        ))) : null,
        (session.checkpoints ?? []).length ? h("h3", {}, `Checkpoint, round ${(session.checkpoints ?? []).length}`) : null,
        (session.checkpoints ?? []).slice(-1).map((c) => h(
          "ul",
          {},
          h("li", {}, `Learned: ${c.learned ?? ""}`),
          (c.subthreads ?? []).length ? h("li", {}, `Open: ${(c.subthreads ?? []).length} sub-threads`) : null,
          (c.next_targets ?? []).length ? h("li", {}, `Next: ${(c.next_targets ?? []).join(", ")}`) : null
        )),
        (session.writes ?? []).length ? h("h3", {}, "Written") : null,
        // One line per note: a note written twice in a thread is listed once.
        (session.writes ?? []).length ? h("ul", {}, session.writes.filter((w, i, all) => !w.path || all.findIndex((x) => x.path === w.path) === i).map((w) => h("li", {}, w.path && !String(w.tool ?? "").startsWith("project_") ? link(w.path, pathName(w.path), this.hooks.openNote) : w.path ? h("span", {}, h("code", {}, String(w.path)), " ", h("span", { class: "dim" }, "(project file)")) : w.tool))) : null
      );
    }
    question(session, q) {
      const box = h("div", { class: "question" }, h("p", {}, q.question));
      const send = async (answer) => {
        try {
          const out = await this.api.tool("answer", { question_id: q.id, answer }, session?.session ?? "");
          if (out.error) throw new Error(String(out.detail ?? out.error));
          this.hooks.onSession(out.session ?? session);
          if (!out.resumed) this.hooks.resend("Carry on from my answer.");
        } catch (e) {
          box.append(h("div", { class: "error" }, e.message));
        }
      };
      const offering = offeringAsked(q);
      if ((q.options ?? []).length) {
        box.append(h(
          "div",
          { class: "row" },
          q.options.map((o) => h("button", { onclick: () => send(o) }, o)),
          offering && this.hooks.openOffering ? h("button", { class: "ghost", onclick: () => this.hooks.openOffering(offering) }, "Read the draft") : null
        ));
      } else {
        const input = h("input", { type: "text", "aria-label": q.question, placeholder: "Your answer" });
        box.append(h(
          "div",
          { class: "row" },
          input,
          h("button", { onclick: () => input.value.trim() && send(input.value.trim()) }, "Answer")
        ));
      }
      return box;
    }
  };
  function inspectorRequirements(view) {
    const direct = namedRows(view.requirements, "id");
    if (direct.length) return direct;
    const grouped = /* @__PURE__ */ new Map();
    for (const row of namedRows(view.predicates, "id")) {
      const requirement = String(row.requirement ?? "Requirement");
      let parent = grouped.get(requirement);
      if (!parent) {
        parent = {
          id: requirement,
          text: row.requirement_text,
          closure: row.closure,
          status: row.status,
          revision: row.revision,
          predicates: []
        };
        grouped.set(requirement, parent);
      }
      parent.predicates.push({
        ...row,
        text: row.predicate ?? row.text,
        outcome: row.outcome ?? row.result?.outcome ?? (row.result?.stale ? "stale" : "not_checked"),
        verifier: row.verifier ?? row.authority,
        decision_path: row.decision_path ?? row.decision?.path,
        missing_subject_keys: row.missing_subject_keys ?? row.missing_bindings
      });
    }
    return [...grouped.values()];
  }
  function namedRows(value, idKey) {
    if (Array.isArray(value)) return value.flatMap((row) => {
      if (row && typeof row === "object") return [row];
      return row === void 0 || row === null || row === "" ? [] : [{ [idKey]: String(row) }];
    });
    if (!value || typeof value !== "object") return [];
    return Object.entries(value).map(([id, raw]) => {
      if (raw && typeof raw === "object" && !Array.isArray(raw))
        return { [idKey]: id, ...raw };
      return { [idKey]: id, value: raw };
    });
  }
  function predicateRows(value, requirementId) {
    if (Array.isArray(value)) return value.filter((row) => row && typeof row === "object");
    if (!value || typeof value !== "object") return [];
    return Object.entries(value).map(([text, raw], index) => {
      if (raw && typeof raw === "object" && !Array.isArray(raw))
        return { text, id: `${requirementId}.p${index + 1}`, ...raw };
      return { text, id: `${requirementId}.p${index + 1}`, outcome: raw };
    });
  }
  function safeClass(value) {
    return value.toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-|-$/g, "") || "unknown";
  }
  function changedFiles(edits) {
    return h(
      "div",
      { class: "inspector-edits" },
      h("h4", {}, "Files changed after earlier checks"),
      h("p", { class: "dim" }, "Each change advanced the audit epoch, so every requirement checked before it is stale, not only those that read the changed file."),
      h("ul", {}, edits.map((edit) => h(
        "li",
        {},
        h("code", {}, String(edit.path ?? "")),
        ` \xB7 ${String(edit.source ?? "edited")}${edit.fingerprint === "" ? " \xB7 deleted" : ""}${edit.epoch !== void 0 ? ` \xB7 epoch ${String(edit.epoch)}` : ""}`
      )))
    );
  }
  function statusLabel(value) {
    const labels = {
      not_checked: "not checked",
      no_suitable_tool: "no suitable tool",
      human_accepted: "person accepted",
      inconclusive: "inconclusive"
    };
    return labels[value] ?? value.replace(/_/g, " ");
  }
  function closureLabel(value) {
    const labels = {
      authoritative: "Core-verifiable requirement",
      partial: "Partial evidence requirement",
      human_judgment: "Person-acceptance requirement"
    };
    return labels[value] ?? value.replace(/_/g, " ");
  }
  function decisionLabel(value) {
    const labels = {
      core_verification: "Core verification from exact or bounded checks",
      person_acceptance: "Person acceptance of an exact artifact \u2014 not verification",
      partial_only: "Advisory or partial support only",
      partial: "Advisory or partial support only",
      acceptance: "Person acceptance \u2014 not verification"
    };
    return labels[value] ?? (value ? value.replace(/_/g, " ") : "Not established yet");
  }
  function displayValue(value) {
    if (typeof value === "string") return value;
    if (typeof value === "number" || typeof value === "boolean") return String(value);
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  function pathName(path) {
    return path.split("/").pop().replace(/\.md$/, "");
  }
  function sentence(text) {
    const t = text.trim();
    return t ? t[0].toUpperCase() + t.slice(1) + (/[.!?]$/.test(t) ? "" : ".") : "";
  }
  function refusalView(r) {
    const known = /* @__PURE__ */ new Set(["error", "refused", "rule", "detail", "tool"]);
    const extra = Object.fromEntries(Object.entries(r).filter(([k]) => !known.has(k)));
    return h(
      "div",
      { class: "refusal" },
      `refused (${String(r.refused ?? r.error)}): ${String(r.detail ?? "")}`,
      Object.keys(extra).length ? h(
        "details",
        { class: "refusal-details" },
        h("summary", {}, "Details"),
        h("pre", {}, JSON.stringify(extra, null, 2))
      ) : null
    );
  }
  function stopReasonView(stop) {
    const who = stop.by === "person" ? "you" : stop.by === "core" ? "the Core" : String(stop.by ?? "the Core");
    return h(
      "p",
      { class: "inspector-stop" },
      h("strong", {}, `${stop.status === "failed" ? "Failed" : "Stopped"}, by ${who}`),
      stop.reason ? `: ${String(stop.reason)}` : "",
      stop.epoch !== void 0 ? ` (epoch ${String(stop.epoch)})` : ""
    );
  }
  function toolTarget(args) {
    const clip = (s) => s.length > 72 ? `${s.slice(0, 69)}\u2026` : s;
    const sp = typeof args?.source_project === "string" ? args.source_project.trim() : "";
    const tp = typeof args?.target_project === "string" ? args.target_project.trim() : "";
    if (sp && tp) return clip(`${sp} \u2192 ${tp}`);
    const src = typeof args?.source === "string" ? args.source.trim() : "";
    if (src && tp) return clip(`${src} \u2192 ${tp}`);
    for (const key of [
      "path",
      "folder",
      "source",
      "file",
      "project",
      "note",
      "offering",
      "ticket_id",
      "run_id",
      "item_id",
      "target",
      "url",
      "handle",
      "commission_id",
      "name",
      "query"
    ]) {
      const val = args?.[key];
      if (typeof val === "string" && val.trim()) return clip(val.trim());
    }
    if (Array.isArray(args?.item_ids) && args.item_ids.length) {
      const first = String(args.item_ids[0] ?? "").trim();
      if (first) return clip(args.item_ids.length === 1 ? first : `${first} +${args.item_ids.length - 1}`);
    }
    return "";
  }
  function summarise(tool, r, openNote, effect = "write") {
    if (r.error === "refused" || r.refused) return refusalView(r);
    if (r.error) return h("span", {}, `failed: ${r.detail ?? r.error}`);
    if (Array.isArray(r.results)) {
      const found = r.results.slice(0, 3).filter((x) => x.name);
      const frag = h(
        "span",
        {},
        `${r.results.length} result${r.results.length === 1 ? "" : "s"}`,
        r.verdict ? ` \xB7 ${r.verdict}` : "",
        found.length ? " \xB7 " : ""
      );
      found.forEach((x, i) => {
        if (i) frag.append(", ");
        if (x.kind === "topic") frag.append(h("span", { class: "dim" }, `${x.name} (topic)`));
        else frag.append(link(x.fields?.path ?? x.name, x.name, openNote));
      });
      return frag;
    }
    if (r.promoted && typeof r.promoted === "string") return h("span", {}, "wrote ", link(r.promoted, pathName(r.promoted), openNote));
    if (r.staged && typeof r.staged === "string") return h("span", {}, `staged ${pathName(r.staged)}`);
    if (r.opened) return h("span", {}, `opened a thread (${(r.phases ?? []).join(" \u2192 ")})`);
    if (r.moved) return h("span", {}, `moved to ${PHASE_LABEL[r.moved] ?? r.moved}`);
    if (r.moved === false) return h("span", {}, "stayed: the phase is not finished");
    if (r.closed === false) {
      const missing = Array.isArray(r.missing) ? r.missing.map((m) => String(m)).slice(0, 3) : [];
      return h("span", {}, "did not close", missing.length ? `: still needs ${missing.join("; ")}` : "");
    }
    if (r.question_id && r.answer !== void 0) return h("span", {}, `asked and answered: \u201C${String(r.answer).slice(0, 80)}\u201D`);
    if (r.needs_person || r.question_id) return h("span", {}, "asked you a question (see the plan)");
    if (tool === "get_note" && r.name) return h("span", {}, "read ", link(r.path ?? r.name, r.name, openNote));
    if (tool === "list_files" && typeof r.folder === "string") {
      const count = Array.isArray(r.entries) ? r.entries.length : 0;
      return h("span", {}, "listed ", h("code", {}, r.folder || "/"), ` (${count})`);
    }
    if (tool === "check_quote" && typeof r.source_path === "string") {
      return h("span", {}, r.card_only ? "summary card only, not citable: " : r.found ? "verified quote in " : "checked quote in ", h("code", {}, r.source_path));
    }
    if (tool === "read_project" || tool === "project_map") return h("span", {}, "read ", h("code", {}, String(r.path || r.project || "the project")));
    if ((tool === "project_edit" || tool === "project_restore") && typeof r.path === "string") {
      return h("span", {}, r.dry_run ? "proposed an edit to " : "edited ", h("code", {}, r.path));
    }
    if (r.path && typeof r.path === "string") {
      if (effect === "read") return h("span", {}, "read ", h("code", {}, r.path));
      return h("span", {}, "wrote ", link(r.path, pathName(r.path), openNote));
    }
    return h("span", {}, "done");
  }

  // src/model_order.ts
  function orderModels(models, slot) {
    const recommended = (m) => slot > 0 && String(m.profile?.suggested_tier ?? "") === `Tier_${slot}`;
    const rank = (m) => {
      const r = m.profile?.recommendation_rank;
      return recommended(m) && Number.isInteger(r) && r > 0 ? r : Number.POSITIVE_INFINITY;
    };
    return models.map((m, i) => ({ m, i })).sort((a, b) => Number(recommended(b.m)) - Number(recommended(a.m)) || rank(a.m) - rank(b.m) || a.i - b.i).map(({ m }) => m);
  }

  // src/panels.ts
  var MODES = [
    ["plan", "Plan", "Reads and searches. Writes are refused: the librarian proposes instead."],
    ["ask", "Ask permission", "Every write pauses for you, with Allow once, Allow for this session, or Deny."],
    ["auto", "Auto", "Writes within the phase gate and the vault's settings. Sensitive material still waits for you."]
  ];
  var ACTIONS = {
    "deep-read-staged": ["Deep-read staged sources", ""],
    "review-conversation": ["Review this conversation for sources", ""],
    "weekly-review": ["Weekly review of a pursuit", ""]
  };
  var PROVIDERS = {
    deepinfra: "DeepInfra",
    openai: "OpenAI",
    anthropic: "Anthropic",
    local: "Local server"
  };
  var SEEDED = /* @__PURE__ */ new Set(["deepinfra", "openai", "anthropic", "local"]);
  function providerLabel(id) {
    const s = String(id ?? "");
    const norm = s.startsWith("preset-") && SEEDED.has(s.slice("preset-".length)) ? s.slice("preset-".length) : s;
    return PROVIDERS[norm] ?? s;
  }
  var ROLES = ["leads the session", "writes notes", "small tasks"];
  function profileMeta(m) {
    if (m.profiling === "queued") return "profiling: awaiting your review in Staging";
    const p = m.profile;
    if (!p) return "unprofiled";
    const parts = p.shared ? ["shared profile"] : [];
    if (p.suggested_tier) parts.push(String(p.suggested_tier).replace(/_/g, " "));
    if (p.task_class) parts.push(`${p.field_authorship?.task_class === "owner_created" ? "Owner" : "Card"} class: ${String(p.task_class).replace(/_/g, " ")}`);
    const bestFor = p.best_for ?? [];
    if (bestFor.length) parts.push(bestFor.map((t) => String(t).replace(/_/g, " ")).join(", "));
    if (p.context_length) parts.push(`${Math.round(p.context_length / 1e3)}k ctx`);
    if (p.price_input_per_1m || p.price_output_per_1m) {
      parts.push(`$${p.price_input_per_1m ?? 0} / $${p.price_output_per_1m ?? 0} per 1M`);
    }
    parts.push(p.tool_calling === true ? "tool calling" : p.tool_calling === false ? "no tool calling" : "tool calling unknown");
    return parts.filter(Boolean).join(" \xB7 ");
  }
  function sameHost(a, b) {
    const norm = (v) => {
      const s = String(v ?? "");
      return s.startsWith("preset-") && SEEDED.has(s.slice("preset-".length)) ? s.slice("preset-".length) : s;
    };
    return norm(a) === norm(b);
  }
  function adapterMeta(m) {
    const adapter = m.adapter;
    if (!adapter || typeof adapter !== "object") return "";
    const expectation = adapter.expectation && typeof adapter.expectation === "object" ? adapter.expectation : {};
    const capabilities = adapter.capabilities && typeof adapter.capabilities === "object" ? adapter.capabilities : {};
    const parts = [`adapter: ${String(adapter.id ?? "unknown").replace(/_/g, " ")}`];
    if (!expectation.id) parts.push("no model expectation yet");
    else if (capabilities.tool_use === "unknown") parts.push("tool behaviour unverified");
    else if (capabilities.tool_use === "false") parts.push("tool use unsupported");
    else parts.push(`expectation: ${String(expectation.status ?? "reviewed")}`);
    return parts.join(" \xB7 ");
  }
  function adapterNote(m) {
    const adapter = m.adapter;
    if (!adapter || typeof adapter !== "object") return "";
    const capabilities = adapter.capabilities && typeof adapter.capabilities === "object" ? adapter.capabilities : {};
    if (capabilities.tool_use === "false") return "Tool use unsupported";
    if (capabilities.tool_use === "unknown") return "Tool support unverified";
    return "";
  }
  var Popover = class {
    /** `id` is mount-unique; `kind` is the stable class the stylesheet targets. */
    constructor(id, label, button, kind = "") {
      this.button = button;
      this.observer = null;
      this.el = h("div", { class: `lib-popover ${kind}`, id, hidden: true, role: "dialog", "aria-label": label });
      button.setAttribute("aria-haspopup", "true");
      button.setAttribute("aria-expanded", "false");
      button.setAttribute("aria-controls", id);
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
    get open() {
      return !this.el.hidden;
    }
    clampPosition() {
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
    focusFirst() {
      this.el.querySelector("input:not([disabled]), select:not([disabled]), textarea:not([disabled]), button:not([disabled])")?.focus();
    }
    show(on) {
      const wasOpen = this.open;
      const focusInside = this.el.contains(document.activeElement);
      this.el.hidden = !on;
      this.button.setAttribute("aria-expanded", String(on));
      if (on) {
        this.clampPosition();
        this.focusFirst();
      } else if (wasOpen && focusInside) this.button.focus();
    }
    dispose() {
      this.observer?.disconnect();
      this.observer = null;
    }
  };
  function renderModes(pop, api, mode, report, radioName = "librarian-mode") {
    let confirmed = mode;
    const group = h(
      "div",
      { role: "radiogroup", "aria-label": "Permission mode" },
      MODES.map(([value, label, help]) => h(
        "label",
        { class: "opt" },
        h("input", {
          type: "radio",
          name: radioName,
          value,
          checked: value === mode,
          onchange: async (event) => {
            try {
              await api.post("/api/mode", { mode: value });
              confirmed = value;
            } catch (e) {
              const radios = event.target.closest("[role=radiogroup]")?.querySelectorAll(`input[name="${radioName}"]`) ?? [];
              radios.forEach((radio) => {
                radio.checked = radio.value === confirmed;
              });
              report(`Mode not changed: ${e.message}`);
            }
          }
        }),
        h("span", {}, label, h("small", {}, help))
      ))
    );
    clear(
      pop.el,
      h("h4", {}, "Permission mode"),
      group,
      h("p", { class: "note" }, "Starting a workflow from the paperclip menu is the permission for its steps: they are not asked about again. Everything else follows this mode.")
    );
  }
  function renderWorkflows(pop, api, queued, pipelines, report, needs = {}, radioName = "librarian-workflow", scope = "", back = () => void 0, conversationSnapshot = () => "") {
    const extra = pipelines.filter((p) => !queued.includes(p) && !p.startsWith("review-item"));
    const run = async (name, inputs = {}) => {
      pop.show(false);
      try {
        await api.post("/api/actions", { name, inputs });
      } catch (e) {
        report(e.message);
      }
    };
    const agentIngest = async () => {
      let known = [];
      try {
        const out = await api.get("/api/folders");
        known = [...new Set((out.cards ?? []).filter((c) => c.source_root).map((c) => String(c.source_root).split("\\").join("/")))].sort();
      } catch {
      }
      const listId = `${radioName}-ingest-folders`;
      const folder = h("input", {
        type: "text",
        class: "f",
        list: listId,
        id: `${radioName}-ingest-path`,
        "aria-label": "Folder to ingest",
        placeholder: "Full folder path, e.g. C:/Users/you/Documents/Research"
      });
      const notes = h("textarea", {
        class: "f",
        rows: 4,
        id: `${radioName}-ingest-notes`,
        "aria-label": "Anything the librarian should consider",
        placeholder: "Optional: what this work is, what to prioritise or leave out, which subfolders are external research\u2026"
      });
      const note = h("p", { class: "note", role: "status" });
      folder.addEventListener("input", () => {
        note.textContent = "";
      });
      clear(
        pop.el,
        h("h4", {}, "Ingest a folder with the librarian"),
        h("p", { class: "note" }, "The librarian looks at the folder, asks what to pay attention to, proposes an order, and runs the ingest once you agree. Approving the sources and starting the batch stay yours."),
        h("label", { class: "f", for: folder.id }, "Folder"),
        folder,
        h("datalist", { id: listId }, known.map((p) => h("option", { value: p }))),
        browseButton(api, folder, note, "Choose the folder to ingest"),
        note,
        h("label", { class: "f", for: notes.id }, "Anything it should know first"),
        notes,
        h(
          "div",
          { class: "row2" },
          h("button", { class: "primary", onclick: async () => {
            const path = cleanPath(folder.value);
            if (!path) {
              note.textContent = "Choose the folder first.";
              folder.focus();
              return;
            }
            try {
              await api.post("/api/chat/ingest", { path, notes: notes.value });
              pop.show(false);
            } catch (e) {
              note.textContent = e.message;
            }
          } }, "Talk it through with the librarian"),
          h("button", { class: "ghost", onclick: () => back() }, "Back")
        )
      );
      folder.focus();
    };
    const start = (name) => async () => {
      if (name === "ingest-folder") {
        await agentIngest();
        return;
      }
      const wanted = needs[name];
      if (!wanted || !Object.keys(wanted).length) {
        await run(name);
        return;
      }
      const fields = {};
      const formError = h("p", { class: "error", role: "alert", hidden: true });
      const clearErr = () => {
        formError.hidden = true;
        formError.textContent = "";
      };
      const rows = await Promise.all(Object.keys(wanted).map(async (key) => {
        let el;
        let extraNote = null;
        let labelText = key;
        if (key === "project") {
          labelText = "Pursuit";
          let names = [];
          try {
            const listing = await api.get("/api/files?dir=Projects");
            names = (listing.entries ?? []).filter((e) => e.kind !== "dir").map((e) => String(e.name).replace(/\.md$/, ""));
          } catch {
          }
          el = names.length ? h("select", { class: "f" }, names.map((n) => h("option", { value: n }, n))) : h("input", { type: "text", class: "f", placeholder: "the pursuit's name" });
          if (!names.length) {
            extraNote = h(
              "p",
              { class: "note" },
              "No pursuits exist in this library yet. Ask the librarian to create a project first, or enter an existing pursuit name."
            );
          }
        } else if (key === "path" || key === "folder" || key === "root") {
          let known = [];
          try {
            const out = await api.get("/api/folders");
            known = [...new Set((out.cards ?? []).filter((c) => c.source_root).map((c) => String(c.source_root).split("\\").join("/")))].sort();
          } catch {
          }
          const listId = `${radioName}-folders-${name}`;
          el = h("input", {
            type: "text",
            class: "f",
            list: listId,
            placeholder: "Full folder path, e.g. C:/Users/you/Documents/Research (Explorer: Copy as path)"
          });
          const options = h("datalist", { id: listId }, known.map((p) => h("option", { value: p })));
          el.id = `${radioName}-queue-${name}-${key}`;
          el.addEventListener("input", clearErr);
          fields[key] = el;
          const note = h("p", { class: "note", role: "status" });
          return h(
            "div",
            {},
            h("label", { class: "f", for: el.id }, "Folder"),
            el,
            options,
            browseButton(api, el, note, "Choose the folder to ingest"),
            note
          );
        } else if (name === "review-conversation" && key === "text") {
          labelText = "Conversation excerpt or topic";
          const snapshot = conversationSnapshot();
          el = h("textarea", {
            class: "f",
            rows: 4,
            placeholder: "Paste conversation text or describe the topic to find relevant sources\u2026"
          });
          el.value = snapshot;
          extraNote = h("p", { class: "note" }, snapshot ? "Pre-filled from your recent conversation. Edit or narrow it before starting." : "No messages in this conversation yet \u2014 enter a topic or paste text to match against library sources.");
        } else {
          labelText = key.replace(/_/g, " ");
          el = h("input", { type: "text", class: "f", placeholder: labelText });
        }
        el.id = `${radioName}-queue-${name}-${key}`;
        el.addEventListener("input", clearErr);
        el.addEventListener("change", clearErr);
        fields[key] = el;
        return h("div", {}, h("label", { class: "f", for: el.id }, labelText), el, extraNote);
      }));
      clear(
        pop.el,
        h("h4", {}, (ACTIONS[name] ?? [name])[0]),
        WORKFLOWS[name] ? h("p", { class: "note" }, WORKFLOWS[name].does) : null,
        WORKFLOWS[name]?.result ? h("p", { class: "note" }, h("strong", {}, "Result: "), WORKFLOWS[name].result) : null,
        rows,
        formError,
        h(
          "div",
          { class: "row2" },
          h("button", { class: "primary", onclick: () => {
            clearErr();
            const inputs = Object.fromEntries(Object.entries(fields).map(([k, el]) => [
              k,
              ["path", "folder", "root"].includes(k) ? cleanPath(el.value) : el.value.trim()
            ]));
            const emptyKey = Object.keys(inputs).find((k) => !inputs[k]);
            if (emptyKey) {
              formError.hidden = false;
              formError.textContent = "Fill in every required field first.";
              fields[emptyKey]?.focus();
              return;
            }
            void run(name, inputs);
          } }, "Start"),
          h("button", { class: "ghost", onclick: () => back() }, "Back")
        )
      );
    };
    return [
      h("h4", { class: "gap" }, "Run a workflow"),
      scope ? h("p", { class: "note" }, scope) : null,
      // What it does is the hint (hover or focus); what it leaves behind is always in view.
      ...queued.map((name) => h(
        "button",
        {
          class: "menuitem",
          "data-command": name,
          onclick: start(name),
          title: workflowHint(name) || void 0
        },
        COMMANDS[name] ?? (ACTIONS[name] ?? [name])[0],
        WORKFLOWS[name]?.result ? h("small", { class: "outcome" }, h("strong", {}, "Result: "), WORKFLOWS[name].result) : h("small", {}, (ACTIONS[name] ?? ["", "A pipeline."])[1])
      )),
      extra.length ? h("h4", { class: "gap" }, "This vault's pipelines") : null,
      // A pipeline this vault holds is not part of the shipped set: it is not trusted to write
      // unasked, so starting it is not the permission for its steps (the mode still asks).
      ...extra.map((name) => h(
        "button",
        {
          class: "menuitem",
          "data-command": name,
          onclick: start(name),
          title: "Defined in this vault. Its writes still follow your permission mode."
        },
        COMMANDS[name] ?? name,
        h("small", {}, "Its writes still follow your permission mode.")
      ))
    ].filter((e) => e !== null);
  }
  var VISION = /(-vl\b|vl-|vision|ocr|gemma-[34]|qwen3\.[5-9]|llama-4|pixtral|llava|inkling|glimmer)/i;
  var EMBED = /(bge|embed|e5-|gte-|nomic|minilm|mpnet|potion|jina|arctic)/i;
  var NOT_CHAT_MODALITY = /Embedding|Speech|Audio|Text_To_Image|Text_To_Video|Image_To_Image|Image_To_Video|Video/i;
  var NOT_CHAT_NAME = /(^|\/)(bge|embed|e5-|gte-|nomic|minilm|mpnet|jina|arctic)|bria\/|pixverse|lightricks|seedream|seedance|[-_\/](t2v|i2v|t2i)([-_.\/]|$)|image-max|p-image|p-video|asr|whisper|voxtral|transcrib|tts|kokoro|chatterbox|orpheus|higgs/i;
  var isChatModel = (m) => m.profile?.modality ? !NOT_CHAT_MODALITY.test(String(m.profile.modality)) : !NOT_CHAT_NAME.test(String(m.id));
  var ROLE_SLOTS = /* @__PURE__ */ new Set(["oracle", "repair"]);
  var SLOT_KIND = {
    ocr: { label: "Vision models", fits: (m) => m.profile?.modality === "Image_To_Text" || VISION.test(String(m.id)) },
    embeddings: { label: "Embedding models", fits: (m) => m.profile?.modality === "Embeddings" || EMBED.test(String(m.id)) },
    tts: { label: "Speech models", fits: (m) => m.profile?.modality === "Text_To_Speech" || /tts|kokoro|chatterbox|orpheus|speech|higgs/i.test(String(m.id)) },
    stt: { label: "Speech-recognition models", fits: (m) => m.profile?.modality === "Speech_To_Text" || /asr|whisper|voxtral|speech[ _-]?recognition|transcrib/i.test(String(m.id)) }
  };
  var ModelTile = class {
    constructor(pop, api, tiers, keysSaved, setTiers = () => {
    }) {
      this.pop = pop;
      this.api = api;
      this.tiers = tiers;
      this.keysSaved = keysSaved;
      this.setTiers = setTiers;
      this.listings = /* @__PURE__ */ new Map();
      /**
       * Route evidence is deliberately separate from the provider listings.  A
       * listing says what an endpoint returned; readiness says whether the Core
       * can safely use that exact route for the current profile.  Older Cores do
       * not expose this endpoint, so its absence must not make the picker fail.
       */
      this.readiness = /* @__PURE__ */ new Map();
      this.readinessAvailable = false;
      this.coreReadiness = null;
      this.readinessEpoch = 0;
      this.refreshEpoch = 0;
      this.loading = false;
      this.filter = "";
      this.toast = "";
      // R10: a lead the completion suite (M0) has not qualified waits here for the person's
      // recorded "use it anyway", instead of being taken silently.
      this.pendingLead = null;
      // R17: the same tile, choosing one service model (slot 4 OCR, ...) instead of the tiers.
      this.slot = null;
      this.showAll = false;
      this.expandedProviders = /* @__PURE__ */ new Set();
    }
    recentKey() {
      return "recent." + (this.slot?.role ?? this.slot?.name ?? "chat");
    }
    recordRecent(provider, model) {
      try {
        const key = this.recentKey(), rows = JSON.parse(preference(key, "[]"));
        remember(key, JSON.stringify([provider + "/" + model, ...rows.filter((x) => x !== provider + "/" + model)].slice(0, 5)));
      } catch {
      }
    }
    startSlot(name, label, done, current, role) {
      this.pendingLead = null;
      this.slot = { name, label, done, current, role };
      this.showAll = false;
      this.filter = "";
      this.toast = "";
      this.loading = true;
      this.render();
    }
    cancelSlot() {
      if (!this.slot) return false;
      const done = this.slot.done;
      this.endSlot();
      done();
      return true;
    }
    dispose() {
      window.clearTimeout(this.press);
      this.endSlot();
    }
    endSlot() {
      this.slot = null;
      this.pendingLead = null;
      this.filter = "";
    }
    /** Right-click on the slot's own model: the slot is emptied (never filled by a chat
     *  model - R17). */
    async clearSlot() {
      const slot = this.slot;
      try {
        if (ROLE_SLOTS.has(slot.name)) await this.api.post("/api/routes/role", { role: slot.name, route: null });
        else await this.api.post("/api/services", { slot: slot.name, provider: "", model: "" });
        this.slot = null;
        slot.done();
      } catch (e) {
        this.toast = e.message;
        this.render();
      }
    }
    async pickSlot(provider, model) {
      const slot = this.slot;
      if (slot.role !== void 0) {
        const tiers = [...this.tiers()];
        const entry = this.listings.get(provider)?.models?.find((m) => m.id === model);
        if (slot.role > tiers.length) this.toast = "Choose the preceding role first.";
        else if (slot.role === 0 && entry?.profile?.tool_calling === false) this.toast = "This model does not support the tools required to lead.";
        else {
          tiers[slot.role] = { provider, model };
          if (await this.save(tiers)) {
            this.recordRecent(provider, model);
            this.endSlot();
            slot.done();
            return;
          }
        }
        this.render();
        return;
      }
      try {
        if (ROLE_SLOTS.has(slot.name)) await this.api.post("/api/routes/role", { role: slot.name, route: { provider, model } });
        else await this.api.post("/api/services", { slot: slot.name, provider, model });
        this.recordRecent(provider, model);
        this.slot = null;
        slot.done();
      } catch (e) {
        this.toast = e.message;
        this.render();
      }
    }
    async refresh() {
      const refreshId = ++this.refreshEpoch;
      this.loading = true;
      this.render();
      const saved = this.keysSaved();
      await Promise.all(Object.keys(PROVIDERS).map(async (p) => {
        if (p !== "local" && !saved[p]) {
          this.listings.set(p, { status: "no key", models: [] });
          return;
        }
        try {
          this.listings.set(p, await this.api.get(`/api/models?provider=${p}`));
        } catch (e) {
          this.listings.set(p, { status: "error", error: e.message, models: [] });
        }
      }));
      if (refreshId !== this.refreshEpoch) return;
      this.loading = false;
      this.render();
      const epoch = ++this.readinessEpoch;
      void this.refreshReadiness(epoch);
    }
    async refreshReadiness(epoch) {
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
        if (provider && model) this.readiness.set(`${provider}\0${model}`, row);
      }
      if (this.pop.open) this.render();
    }
    routeReadiness(provider, model) {
      return this.readiness.get(`${provider}\0${model}`) ?? null;
    }
    readinessText(value, good, bad, pending) {
      const state = value && typeof value === "object" ? value.ok ?? value.status ?? value.state : value;
      if (state === true || state === "pass" || state === "ready" || state === "passed") return good;
      if (state === false || state === "fail" || state === "blocked" || state === "error") return bad;
      return pending;
    }
    readinessChips(provider, model) {
      if (this.slot && this.slot.role === void 0) return null;
      const row = this.routeReadiness(provider, model);
      if (!row) return null;
      const tiers = this.tiers();
      const selected = tiers.findIndex((t) => sameHost(t.provider, provider) && t.model === model);
      const role = ["lead", "scribe", "clerk"][this.slot?.role ?? (selected >= 0 ? selected : Math.min(tiers.length, 2))];
      const evidence = row.qualification_by_role?.[role] ?? (row.role === role ? row.qualification : null);
      const qualification = evidence?.status ?? "evidence pending";
      const workflow = row.core_workflow ?? row.workflow_ready ?? row.workflow;
      const fixture = row.fixture_preflight ?? row.fixture_ready;
      const health = row.host_health && typeof row.host_health === "object" ? row.host_health.status : row.host_health ?? row.health;
      const workflowLabel = this.readinessText(workflow, "walk ready", "walk blocked", "walk unchecked");
      const fixtureLabel = this.readinessText(fixture, "fixtures ready", "fixture issue", "fixtures unchecked");
      const healthLabel = this.readinessText(health, "host ready", "host issue", "host unchecked");
      const labels = [
        `${role}: ${String(qualification).replace(/_/g, " ")}`,
        evidence?.freshness && !["current", "missing"].includes(evidence.freshness) ? `${role}: ${String(evidence.freshness).replace(/_/g, " ")}` : "",
        row.active_task && row.role !== role ? `${row.task_profile} task: ${String(row.qualification?.status ?? "evidence pending").replace(/_/g, " ")}` : "",
        row.binding_errors?.[role] ? `${role}: route unavailable` : "",
        workflowLabel === "walk blocked" ? workflowLabel : "",
        fixtureLabel === "fixture issue" ? fixtureLabel : "",
        healthLabel === "host issue" ? healthLabel : ""
      ];
      const fullBreakdown = [String(row.detail ?? row.reason ?? row.advisory ?? ""), workflowLabel, fixtureLabel, healthLabel].filter(Boolean).join(" \xB7 ");
      return h(
        "div",
        { class: "readiness", title: fullBreakdown },
        labels.filter((value, index, all) => value && all.indexOf(value) === index).map((value) => h("span", { class: `readiness-chip ${/blocked|issue|experimental|unavailable|stale/i.test(value) ? "warn" : ""}` }, value))
      );
    }
    readinessSummary() {
      if (!this.readinessAvailable) return null;
      const value = this.coreReadiness;
      const status = value && typeof value === "object" ? value.ok ?? value.status ?? value.state : value;
      const good = status === true || status === "pass" || status === "ready" || status === "passed";
      const label = good ? "Core workflow checks ready" : status ? `Core workflow: ${String(status).replace(/_/g, " ")}` : "Core workflow evidence available";
      const detail = value && typeof value === "object" ? String(value.detail ?? value.reason ?? "") : "";
      return h(
        "p",
        { class: `route-summary${good ? "" : " warn"}`, title: detail || void 0 },
        label,
        !good && detail ? h("span", { class: "dim" }, ` \xB7 ${detail}`) : null
      );
    }
    async save(tiers, override = "") {
      try {
        const consent = override ? { override } : {};
        const saved = this.slot?.role === 0 ? await this.api.post("/api/lead", { route: tiers[0], ...consent }) : await this.api.post("/api/tiers", { tiers, ...consent });
        this.pendingLead = null;
        this.setTiers(saved.tiers ?? tiers);
        void this.refreshReadiness(++this.readinessEpoch);
        return true;
      } catch (e) {
        const body = e.body ?? {};
        if (body.needs_override) this.pendingLead = { tiers, lead: String(body.lead ?? "") };
        this.toast = e.message;
        return false;
      }
    }
    overridePrompt() {
      const pending = this.pendingLead;
      if (!pending) return null;
      const reason = h("input", {
        type: "text",
        "aria-label": "Why use it anyway",
        value: "chosen before the completion suite had run"
      });
      return h(
        "div",
        { class: "warn", role: "alert" },
        h("p", {}, this.toast),
        h(
          "div",
          { class: "row2 tight" },
          reason,
          h("button", { class: "primary", onclick: async () => {
            this.toast = "";
            if (await this.save(pending.tiers, reason.value.trim() || "chosen by the person") && this.slot?.role !== void 0) {
              const done = this.slot.done;
              this.endSlot();
              done();
              return;
            }
            this.render();
          } }, "Use it as lead anyway"),
          h("button", { class: "ghost", onclick: () => {
            this.pendingLead = null;
            this.toast = "";
            this.render();
          } }, "Choose another")
        )
      );
    }
    async clearAll() {
      if (await this.save([])) this.toast = "Selection cleared. Click models in order again.";
      this.render();
    }
    async pick(provider, model) {
      if (this.slot) return this.pickSlot(provider, model);
      const tiers = this.tiers();
      const at = tiers.findIndex((t) => sameHost(t.provider, provider) && t.model === model);
      const entry = (this.listings.get(provider)?.models ?? []).find((m) => m.id === model);
      if (at >= 0) {
        this.toast = `${model} is tier ${at + 1}. Right-click it, press Delete, or use Clear selection to start again.`;
      } else if (tiers.length >= 3) {
        this.toast = "All three tiers are chosen. Clear the selection to start again.";
      } else if (tiers.length === 0 && entry?.profile && entry.profile.tool_calling === false) {
        this.toast = `${model} can't lead a session: it is profiled as not supporting tool calling. It can still be chosen as tier 2 or 3.`;
      } else {
        const next = [...tiers, { provider, model }];
        this.toast = next.length === 1 ? "Only tier 1 is chosen, so it also writes notes and runs small tasks. A small tier 3 is usually more reliable on closed questions." : "";
        await this.save(next);
      }
      this.render();
    }
    async profile(provider, model) {
      this.toast = `Profiling ${model}\u2026`;
      this.render();
      try {
        const out = await this.api.tool("ingest", { ref: `model:${provider}:${model}` });
        if (out.error) throw new Error(String(out.detail ?? out.error));
        this.toast = out.status === "already_held" ? `${model} is already catalogued.` : `${model} is staged for review \u2014 accept it under Staging to finish profiling it.`;
      } catch (e) {
        this.toast = `Could not profile ${model}: ${e.message}`;
      }
      await this.refresh();
    }
    render() {
      const tiers = this.tiers();
      const slots = [0, 1, 2].map((i) => {
        const t = tiers[i];
        const fallback = !t && i > 0 && tiers.length ? `uses tier ${Math.min(i, tiers.length)}` : "not chosen";
        return h(
          "span",
          {
            class: "slot",
            title: t ? "Right-click to clear the chosen models" : "",
            oncontextmenu: (e) => {
              if (tiers.length) {
                e.preventDefault();
                void this.clearAll();
              }
            }
          },
          h("span", { class: "badge" }, String(i + 1)),
          t ? `${t.model} \xB7 ${PROVIDERS[t.provider] ?? t.provider}` : h("span", { class: "dim" }, fallback),
          h("span", { class: "dim" }, ` \xB7 ${ROLES[i]}`)
        );
      });
      const filter = h("input", {
        type: "search",
        placeholder: "Filter by name or description, e.g. tool calling, long horizon, 1m ctx",
        "aria-label": "Filter models",
        value: this.filter,
        oninput: (e) => {
          this.filter = e.target.value;
          this.renderGrids(grids);
        }
      });
      const grids = h("div", {});
      if (this.slot) {
        const slot = this.slot;
        const quick = preference("model-view") === "quick";
        let recent = [];
        try {
          recent = JSON.parse(preference(this.recentKey(), "[]"));
        } catch {
        }
        const recentOptions = Object.keys(PROVIDERS).flatMap((p) => (this.listings.get(p)?.models ?? []).filter((m) => recent.includes(p + "/" + m.id)).map((m) => h("button", { class: "ghost", onclick: () => this.pick(p, m.id) }, m.id + " \xB7 " + PROVIDERS[p])));
        clear(
          this.pop.el,
          h(
            "div",
            { class: "tierbar" },
            h("strong", {}, `Choose the ${slot.label} model`),
            h("span", { class: "dim" }, this.showAll ? "Every model is listed. Click one." : slot.role !== void 0 ? "Chat models are listed (embedding, image, video and speech models are hidden). Click one." : `${SLOT_KIND[slot.name]?.label ?? "Matching models"} are listed (by profile, or by name). Click one.`),
            h(
              "button",
              { class: "ghost", onclick: () => {
                this.showAll = !this.showAll;
                this.render();
              } },
              this.showAll ? slot.role !== void 0 ? "Chat models only" : `${SLOT_KIND[slot.name]?.label ?? "Matching models"} only` : "Show all"
            ),
            h("button", { class: "ghost", onclick: () => {
              this.endSlot();
              slot.done();
            } }, "Back to Settings")
          ),
          h("button", { class: "ghost", onclick: () => {
            remember("model-view", quick ? "detailed" : "quick");
            this.render();
          } }, quick ? "Compare all models" : "Quick selection"),
          quick ? h("div", {}, h("h4", {}, "Recently assigned to this role"), recentOptions.length ? recentOptions : h("p", {}, "No recent selection is available. Choose Compare all models.")) : null,
          slot.role !== void 0 ? this.overridePrompt() : null,
          slot.role === void 0 && slot.current?.model ? h("p", { class: "dim" }, `Now: ${slot.current.model}. Right-click it to empty the slot.`) : null,
          this.toast ? h("div", { class: "toast", role: "status" }, this.toast) : null,
          quick ? null : filter,
          quick ? null : grids
        );
        if (!quick) this.renderGrids(grids);
        return;
      }
      clear(
        this.pop.el,
        h(
          "div",
          { class: "tierbar" },
          h("strong", {}, "Chat models"),
          h("span", { class: "dim" }, "Click in order: 1 leads, 2 writes notes, 3 does small tasks. Right-click a chosen model, or a tier, to clear all.")
        ),
        h(
          "div",
          { class: "tierbar" },
          slots,
          tiers.length ? h("button", { class: "ghost", onclick: () => this.clearAll() }, "Clear selection") : null
        ),
        this.readinessSummary(),
        tiers.length < 3 ? h("p", { class: "note" }, `Choosing slot ${tiers.length + 1} (${ROLES[tiers.length]}): models whose profile recommends them for it are listed first.`) : null,
        this.pendingLead ? this.overridePrompt() : this.toast ? h("div", { class: "toast", role: "status" }, this.toast) : null,
        filter,
        grids,
        h("h4", {}, "OCR \xB7 Text to speech \xB7 Embeddings \xB7 Speech to text"),
        h("p", { class: "note locked" }, "These have their own assignments in Settings \u2192 Models & services, each chosen with this same tile and kept with the library."),
        h("p", { class: "note" }, "Models come from each provider's live listing. A profiled model (a Source of kind model) shows its suggested tier and best-for tags (a first guess to confirm or correct), plus context, price and tool calling; an unprofiled one can be profiled, which stages it for your review like any other source. The adapter line is protocol evidence, not a reliability verdict: run the route probe before treating an unverified tool path as ready.")
      );
      this.renderGrids(grids);
    }
    renderGrids(host) {
      if (this.loading && this.listings.size === 0) {
        clear(host, h("p", { class: "dim" }, "Loading models\u2026"));
        return;
      }
      const tiers = this.tiers();
      const words2 = this.filter.toLowerCase().split(/\s+/).filter(Boolean);
      const matches = (m) => {
        const text = `${m.id} ${profileMeta(m)} ${adapterMeta(m)}`.toLowerCase().replace(/_/g, " ");
        return words2.every((w) => text.includes(w));
      };
      const next = this.slot || tiers.length >= 3 ? 0 : tiers.length + 1;
      const recommended = (m) => next > 0 && String(m.profile?.suggested_tier ?? "") === `Tier_${next}`;
      clear(host, Object.entries(PROVIDERS).map(([p, label]) => {
        const listing = this.listings.get(p) ?? { status: "\u2026", models: [] };
        const models = orderModels(listing.models.filter(matches).filter((m) => this.showAll || (this.slot && SLOT_KIND[this.slot.name] ? SLOT_KIND[this.slot.name].fits(m) : isChatModel(m))), next);
        const isChosen = (m) => this.slot ? sameHost(this.slot.current?.provider, p) && this.slot.current?.model === m.id : tiers.some((t) => sameHost(t.provider, p) && t.model === m.id);
        const isFeatured = (m) => isChosen(m) || recommended(m) || !!m.profile || m.profiling === "queued";
        const expanded = !!this.filter.trim() || this.expandedProviders.has(p);
        const featured = models.filter(isFeatured);
        const unprofiled = models.filter((m) => !isFeatured(m));
        const folded = !expanded && unprofiled.length > 15;
        const shown = folded ? [...featured, ...unprofiled.slice(0, 12)] : models.slice(0, 60);
        const hiddenCount = folded ? unprofiled.length - 12 : Math.max(0, models.length - 60);
        const status = listing.status === "ready" ? `${listing.models.length} model${listing.models.length === 1 ? "" : "s"}` : listing.status === "no key" ? "no key saved (Settings \u2192 Providers & keys)" : listing.status === "offline" ? "offline: the local server is not running" : listing.error ? `error: ${listing.error}` : listing.status;
        return h(
          "section",
          { class: "model-provider" },
          h("h4", {}, h("span", { class: `dot ${listing.status === "ready" ? "" : listing.status === "no key" ? "nokey" : "off"}` }), `${label} \xB7 ${status}`),
          shown.length ? h("div", { class: "model-grid" }, shown.map((m) => {
            const inSlot = sameHost(this.slot?.current?.provider, p) && this.slot?.current?.model === m.id;
            const at = this.slot ? inSlot ? 0 : -1 : tiers.findIndex((t) => sameHost(t.provider, p) && t.model === m.id);
            const clear2 = () => this.slot?.role !== void 0 ? void 0 : this.slot ? this.clearSlot() : this.clearAll();
            const rec = at < 0 && recommended(m);
            const readiness = this.readinessChips(p, String(m.id));
            const adapterTip = adapterMeta(m);
            const adapterCue = adapterNote(m);
            let dragged = false, held = false;
            const card = h(
              "button",
              {
                class: `model-card${at >= 0 ? " sel" : ""}${rec ? " rec" : ""}`,
                "aria-pressed": at >= 0 ? "true" : "false",
                title: (this.slot?.role !== void 0 ? adapterTip : at >= 0 ? this.slot ? "Right-click (or Delete) to empty this slot" : "Right-click (or Delete) to clear the chosen models" : m.profile && m.profile.tool_calling === false ? "Profiled as not supporting tool calling: can still be chosen as tier 2 or 3" : adapterTip) || void 0,
                onclick: (e) => {
                  if (held || dragged) {
                    held = dragged = false;
                    e.preventDefault();
                    return;
                  }
                  void this.pick(p, m.id);
                },
                oncontextmenu: (e) => {
                  if (at >= 0) {
                    e.preventDefault();
                    void clear2();
                  }
                },
                onkeydown: (e) => {
                  if (at >= 0 && e.key === "Delete") void clear2();
                },
                ontouchstart: () => {
                  held = dragged = false;
                  window.clearTimeout(this.press);
                  if (at >= 0) this.press = window.setTimeout(() => {
                    held = true;
                    if (card.isConnected && this.pop.open) void clear2();
                  }, 600);
                },
                ontouchmove: () => {
                  dragged = true;
                  window.clearTimeout(this.press);
                },
                ontouchcancel: () => {
                  dragged = true;
                  window.clearTimeout(this.press);
                },
                ontouchend: () => window.clearTimeout(this.press)
              },
              at >= 0 && !this.slot ? h("span", { class: "badge" }, String(at + 1)) : null,
              h("div", { class: "model-name" }, m.id),
              h("div", { class: "model-meta" }, profileMeta(m)),
              adapterCue ? h("div", { class: "model-meta", title: adapterTip }, adapterCue) : null,
              readiness,
              rec ? h("div", { class: "rec-label" }, `Recommended for slot ${next}`) : null
            );
            return h(
              "div",
              { class: "model-card-wrap" },
              card,
              // "local" has no public listing page to profile from (see MODEL_PAGES
              // server-side); offering the action there would only fail loudly.
              p !== "local" && !m.profile && m.profiling !== "queued" ? h("button", {
                class: "profile-link",
                onclick: () => void this.profile(p, m.id)
              }, "Profile this model") : null
            );
          })) : null,
          folded ? h(
            "p",
            { class: "note" },
            h(
              "button",
              { type: "button", class: "ghost", onclick: () => {
                this.expandedProviders.add(p);
                this.renderGrids(host);
              } },
              `Show ${hiddenCount} more models from ${label}`
            ),
            " or type to filter."
          ) : models.length > 60 ? h("p", { class: "note" }, `${models.length - 60} more: type to filter.`) : null
        );
      }));
    }
  };
  async function renderLibraries(pop, api, current, onSwitched) {
    clear(pop.el, h("p", { class: "dim" }, "Loading libraries\u2026"));
    const status = h("p", { class: "note", role: "status" });
    const go = async (path, force = false) => {
      clear(status, `Opening ${path}\u2026`);
      try {
        await api.post("/api/library/switch", { path, force });
        pop.show(false);
        if (onSwitched) await onSwitched();
      } catch (e) {
        const err = e;
        const running = err.body?.running;
        if (err.status === 409 && running) {
          const parts = [
            running.turn ? "a reply in progress" : "",
            Array.isArray(running.actions) && running.actions.length ? `${running.actions.length} workflow(s) running` : "",
            running.waiting_on_person ? `${running.waiting_on_person} question(s) waiting for you` : ""
          ].filter(Boolean);
          clear(
            status,
            `${current} still has ${parts.join(", ")}. `,
            h("button", { class: "ghost", onclick: () => void go(path, true) }, "Switch anyway"),
            // MF-006: the work keeps running, but its outcome is not reported
            // here - it may still fail. Say so rather than promise completion.
            h("small", {}, ` Its running work keeps going in the background, but this window will not show whether it succeeds or fails; switch back to ${current} to check. Unanswered questions time out and park their thread, so it can be resumed later.`)
          );
        } else {
          clear(status, h("span", { class: "error" }, err.message));
        }
      }
    };
    try {
      const out = await api.get("/api/libraries");
      const rows = out.libraries ?? [];
      const path = h("input", {
        type: "text",
        class: "f",
        placeholder: "A library's folder, e.g. D:\\Libraries\\History",
        "aria-label": "Library folder path"
      });
      path.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && path.value.trim()) void go(path.value.trim());
      });
      const nameCounts = /* @__PURE__ */ new Map();
      for (const l of rows) nameCounts.set(l.name, (nameCounts.get(l.name) ?? 0) + 1);
      const shortPath = (p) => {
        const parts = String(p ?? "").split(/[\\/]+/).filter(Boolean);
        return parts.length > 2 ? `\u2026/${parts.slice(-2).join("/")}` : String(p ?? "");
      };
      clear(
        pop.el,
        h("h4", {}, "Libraries"),
        rows.length ? h("div", { class: "libraries-list" }, rows.map((l) => {
          const dup = (nameCounts.get(l.name) ?? 0) > 1;
          const meta = [
            l.missing ? "folder missing" : `opened ${when(l.last_opened)}`,
            dup ? shortPath(l.path) : ""
          ].filter(Boolean).join(" \xB7 ");
          return h(
            "div",
            { class: "libraries-row" },
            h(
              "button",
              {
                class: "libraries-pick",
                disabled: l.current || l.missing,
                title: l.path,
                onclick: () => void go(l.path)
              },
              h("strong", {}, `${l.current ? "\u2713 " : ""}${l.name}`),
              h("small", {}, meta)
            ),
            l.current ? null : h("button", {
              class: "icon-btn",
              title: "Remove from this list (the library itself is untouched)",
              "aria-label": `Forget ${l.name}`,
              onclick: async (event) => {
                const button = event.currentTarget;
                button.disabled = true;
                try {
                  await api.post("/api/libraries/forget", { path: l.path });
                } catch (e) {
                  button.disabled = false;
                  clear(status, h("span", { class: "error" }, `${l.name} was not forgotten: ${e.message}`));
                  return;
                }
                void renderLibraries(pop, api, current, onSwitched);
              }
            }, "\u2715")
          );
        })) : h("p", { class: "dim" }, "Only this library so far."),
        h("h4", { class: "gap" }, "Open another library"),
        h(
          "div",
          { class: "row2 tight" },
          path,
          h("button", { class: "ghost", onclick: () => path.value.trim() && void go(path.value.trim()) }, "Open")
        ),
        h("small", { class: "dim" }, "One library per domain; projects live inside it as pursuits."),
        status
      );
    } catch (e) {
      clear(pop.el, h("p", { class: "error" }, `Could not list libraries: ${e.message}`));
    }
  }
  async function renderSessions(pop, api, attach, reset, library = "this library", libraryPath = "") {
    clear(pop.el, h("p", { class: "dim" }, "Loading threads\u2026"));
    try {
      const out = await api.tool("list_sessions");
      const rows = out.sessions ?? [];
      const sort = h("select", { "aria-label": "Sort sessions" }, h("option", { value: "created" }, "Newest created"), h("option", { value: "parked" }, "Parked first"));
      sort.value = preference("session-order", "created");
      const purposeLabel = {
        apply: "Work",
        explore: "Explore",
        learn: "Learn",
        add_project: "New pursuit",
        start_pursuit: "Start pursuit",
        suggest: "Suggest",
        add_capability: "Capability",
        audited: "Audited"
      };
      const phaseLabel = {
        frame: "Frame",
        need: "Need",
        search: "Search",
        judge: "Judge",
        synthesise: "Synthesise",
        check_out: "Wrap up",
        check_in: "Check in",
        find: "Finding sources",
        plan: "Plan",
        draft: "Draft",
        consolidate: "Consolidate",
        next: "Next steps"
      };
      const paint = () => {
        rows.sort((a, b) => (sort.value === "parked" ? Number(b.status === "parked") - Number(a.status === "parked") : 0) || String(b.opened_at).localeCompare(String(a.opened_at)));
        clear(
          pop.el,
          h(
            "button",
            { class: "menuitem", onclick: () => {
              pop.show(false);
              reset();
            } },
            "New conversation",
            h("small", {}, "The librarian opens a thread when it needs one.")
          ),
          h("h4", { class: "gap", title: libraryPath ? `Kept in ${libraryPath}` : "" }, `Threads in ${library}`),
          sort,
          rows.length ? rows.map((s) => h(
            "button",
            {
              class: "menuitem",
              title: s.id ? `Thread ${s.id}` : void 0,
              onclick: () => {
                pop.show(false);
                attach(s.id);
              }
            },
            `${s.project || s.question || (purposeLabel[String(s.purpose ?? "")] ?? s.purpose)}`,
            h("small", {}, `${purposeLabel[String(s.purpose ?? "")] ?? s.purpose} \xB7 ${s.status} \xB7 ${phaseLabel[String(s.phase ?? "")] ?? s.phase} \xB7 ${when(s.opened_at)}`),
            // MF-009: opening a halted audit history views it; it does not resume it.
            s.audit_history ? h(
              "small",
              { class: "warn-text" },
              ` \xB7 read-only ${s.audit_history} audit history`
            ) : null
          )) : h("p", { class: "dim" }, "No threads in this library yet."),
          h("small", { class: "dim" }, "Another library's threads are under that library: switch to it from the library menu.")
        );
      };
      sort.onchange = () => {
        remember("session-order", sort.value);
        paint();
        sort.focus();
      };
      paint();
    } catch (e) {
      clear(pop.el, h("p", { class: "error" }, `Could not list threads: ${e.message}`));
    }
  }

  // src/presets.ts
  function researchSetups(api, state, refresh) {
    const root = h("details", {}, h("summary", {}, "Named research presets"));
    const list2 = h("div"), preview = h("div"), status = h("p", { role: "status" });
    const name = h("input", { type: "text", "aria-label": "New preset name", placeholder: "Preset name" });
    const read = () => JSON.parse(preference("research-setups", "[]"));
    const snapshot = (title) => {
      const s = state();
      return {
        name: title,
        context: s.working_context ?? "",
        length: s.reply_length ?? "long",
        stance: s.stance ?? "answer",
        tiers: (s.tiers ?? []).map((t) => ({ provider: t.provider, model: t.model, ...t.host_id ? { host_id: t.host_id } : {} }))
      };
    };
    function inspect(setup) {
      const now = snapshot(""), library = String(state().vault_path ?? state().vault);
      const roleNames = ["Lead", "Notes", "Small tasks"];
      const format = (s) => s.tiers.map((r, i) => roleNames[i] + ": " + (r.host_id ?? r.provider) + " / " + r.model).join("; ") || "No explicit roles";
      const apply = (roles) => async (e) => {
        const button = e.currentTarget;
        button.disabled = true;
        try {
          if (library !== String(state().vault_path ?? state().vault)) throw Error("Library changed. Preview the preset again.");
          if (roles) await api.post("/api/tiers", { tiers: setup.tiers });
          else await api.post("/api/context", { working_context: setup.context, reply_length: setup.length, stance: setup.stance });
          await refresh();
          status.textContent = (roles ? "Model roles" : "Chat preferences") + " applied to " + (state().vault_name || state().vault) + ".";
          inspect(setup);
        } catch (err) {
          status.textContent = err.message;
          button.disabled = false;
        }
      };
      clear(
        preview,
        h("h4", {}, setup.name + " \u2192 " + (state().vault_name || state().vault)),
        h("p", {}, "Saved chat instructions: ", now.context || "(empty)", " \u2192 ", setup.context || "(empty)"),
        h("p", {}, now.length + " / " + now.stance + " \u2192 " + setup.length + " / " + setup.stance),
        h("button", { class: "ghost", onclick: apply(false) }, "Apply chat preferences"),
        h("p", {}, format(now) + " \u2192 " + format(setup)),
        h("small", {}, "Role changes also update defaults for libraries without their own choices."),
        h("button", { class: "ghost", onclick: apply(true) }, "Apply model roles")
      );
    }
    function paint() {
      try {
        clear(list2, read().map((setup) => h(
          "div",
          { class: "row2" },
          h("strong", {}, setup.name),
          h("button", { class: "ghost", onclick: () => inspect(setup) }, "Preview"),
          h("button", { class: "ghost", onclick: () => {
            remember("research-setups", JSON.stringify(read().filter((row) => row.name !== setup.name)));
            clear(preview);
            paint();
          } }, "Remove preset")
        )));
      } catch {
        status.textContent = "Saved presets could not be read.";
      }
    }
    root.append(
      h("p", {}, "Save this library\u2019s current chat instructions, length, stance and model roles in this browser. Preview changes before applying them to another library at this address."),
      name,
      h("button", { class: "ghost", onclick: () => {
        try {
          const rows = read(), title = name.value.trim();
          if (!title || rows.some((r) => r.name === title)) {
            status.textContent = "Enter a unique preset name.";
            return;
          }
          remember("research-setups", JSON.stringify([...rows, snapshot(title)]));
          name.value = "";
          status.textContent = "Preset saved.";
          paint();
        } catch {
          status.textContent = "Could not save the preset in this browser.";
        }
      } }, "Save current settings as preset"),
      list2,
      preview,
      status
    );
    paint();
    return root;
  }

  // src/settings.ts
  var GROUPS = [
    ["Environment", [["commands", "Commands & shortcuts"], ["connections", "Providers & keys"], ["mcp", "Tools & integrations"]]],
    ["Current library", [
      ["models", "Models & services"],
      ["context", "Chat behaviour"],
      ["review", "Review & promotion"],
      ["permissions", "Permissions"],
      ["projects", "Project access"],
      ["methods", "Methods & lenses"],
      ["topics", "Topics & organisation"]
    ]],
    ["Advanced", [["profiles", "Agent profiles"], ["health", "Health & diagnostics"]]]
  ];
  var CHAT_ROLES = [
    ["Lead", "Plans and coordinates the research session"],
    ["Notes", "Writes source descriptions and notes"],
    ["Small tasks / reviewer", "Handles bounded tasks and advisory checks"]
  ];
  var SERVICE_NAMES = {
    ocr: "Document reading / OCR",
    tts: "Read aloud",
    stt: "Speech recognition",
    embeddings: "Semantic search"
  };
  var CURATED_SKILLS = [
    {
      id: "semantic-scholar",
      name: "Semantic Scholar",
      description: "Search papers, citations and authors - fills the literature gap.",
      command: "uvx",
      args: ["s2-mcp-server==1.7.4"],
      // pinned: see mcp_client.unpinned
      env: { SEMANTIC_SCHOLAR_API_KEY: "${SEMANTIC_SCHOLAR_API_KEY}" }
    },
    {
      id: "playwright",
      name: "Playwright browser",
      description: "Open and read web pages in a real, headless browser - for pages a plain fetch can't read.",
      command: "npx",
      args: ["-y", "@playwright/mcp@0.0.82", "--headless", "--isolated"],
      env: {}
    },
    {
      id: "apify",
      name: "Apify (web search and scrapers)",
      description: "Search the web and fetch pages (RAG web browser), plus ready-made scrapers. Needs APIFY_TOKEN.",
      command: "npx",
      args: ["-y", "@apify/actors-mcp-server@0.16.0"],
      env: { APIFY_TOKEN: "${APIFY_TOKEN}" }
    }
  ];
  var Settings = class {
    constructor(api, state, refresh, manageKeys, chooseModel, native = false, runCommand = () => {
    }, fieldId = (base) => base) {
      this.api = api;
      this.state = state;
      this.refresh = refresh;
      this.manageKeys = manageKeys;
      this.chooseModel = chooseModel;
      this.native = native;
      this.runCommand = runCommand;
      this.fieldId = fieldId;
      this.dialog = h("dialog", { class: "lib-dialog settings", "aria-label": "Settings" });
      this.page = "models";
      this.body = h("section", { class: "settings-content" });
      this.libraryName = h("span", { class: "settings-library" });
      this.codeFooter = h("footer", { class: "settings-footer note" });
      this.compact = h("select", { "aria-label": "Settings section" });
      this.links = /* @__PURE__ */ new Map();
      this.drafts = /* @__PURE__ */ new Map();
      this.dirty = false;
      this.draftLibrary = "";
      this.searchResults = h("div", { class: "settings-results", hidden: true });
      this.search = h("input", { type: "search", placeholder: "Find a setting", "aria-label": "Find a setting" });
      this.expandedServices = /* @__PURE__ */ new Set();
      this.healthTimer = 0;
      this.focusService = "";
      this.dialog.addEventListener("close", () => {
        if (!this.dialog.open) this.stopHealth();
      });
      const nav = h("nav", { class: "settings-nav", "aria-label": "Settings sections" });
      for (const [group, pages] of GROUPS) {
        const options = h("optgroup", { label: group });
        nav.append(h("h3", {}, group));
        for (const [id, label] of pages) {
          const link2 = h("button", { type: "button", onclick: () => this.open(id) }, label);
          this.links.set(id, link2);
          nav.append(link2);
          options.append(h("option", { value: id }, label));
        }
        this.compact.append(options);
      }
      this.search.oninput = () => this.findSettings();
      this.body.addEventListener("input", (e) => {
        if ((this.page === "context" || this.page === "topics") && e.target instanceof HTMLElement && e.target.closest("input,textarea,select")) this.dirty = true;
      });
      this.compact.onchange = () => this.open(this.compact.value);
      this.layoutEl = h("div", { class: "settings-layout" }, nav, this.body);
      this.dialog.append(
        h(
          "header",
          { class: "dlg-head" },
          h("strong", {}, "Settings"),
          this.libraryName,
          this.search,
          h("button", { class: "ghost push", onclick: () => this.dialog.close() }, "Close")
        ),
        this.searchResults,
        this.compact,
        this.layoutEl,
        this.codeFooter
      );
    }
    paintCodeStamp() {
      const state = this.state();
      const code = state.code ?? {};
      const version = state.version ? `v${state.version}` : "";
      const commit = code.commit ? `commit ${code.commit}` : "";
      const tree = code.source_tree ? `(${code.source_tree})` : "";
      const parts = [version, commit, tree].filter(Boolean);
      this.codeFooter.textContent = parts.length ? `Core: ${parts.join(" \xB7 ")}` : "";
      const details = [
        code.module ?? "",
        code.ui_build_id ? `build ${code.ui_build_id}` : "",
        code.ui_js_sha256 ? `ui ${code.ui_js_sha256.slice(0, 12)}` : ""
      ].filter(Boolean);
      this.codeFooter.title = details.join(" \xB7 ");
    }
    open(page = this.page) {
      this.stopHealth();
      this.paintCodeStamp();
      const library = String(this.state().vault_path ?? this.state().vault ?? "");
      if (library !== this.draftLibrary) {
        this.drafts.clear();
        this.dirty = false;
        this.draftLibrary = library;
      }
      if (this.dirty) this.drafts.set(this.page, Array.from(this.body.childNodes));
      this.page = page;
      this.search.value = "";
      this.searchResults.hidden = true;
      this.layoutEl.hidden = false;
      this.compact.hidden = false;
      const draft = this.drafts.get(page);
      this.dirty = !!draft;
      if (draft) {
        clear(this.body, draft);
        this.updateNav();
      } else this.render();
      if (!this.dialog.open) this.dialog.showModal();
    }
    syncState() {
      const state = this.state(), tiers = state.tiers ?? [];
      const library = state.vault_name || state.vault;
      this.libraryName.textContent = library ? `Library: ${library}` : "Opening library\u2026";
      this.paintCodeStamp();
      if (this.page !== "models") return;
      this.body.querySelectorAll(".lib-settings-role:not(.lib-role-slot)").forEach((row, i) => {
        const selected = tiers[i], fallback = tiers[tiers.length - 1];
        const assignment = row.querySelector(".lib-settings-assignment");
        assignment.textContent = selected ? `${selected.model} \xB7 ${providerLabel(selected.provider)}` : i > tiers.length ? `Choose ${CHAT_ROLES[i - 1][0]} first` + (fallback ? ` \xB7 currently uses ${fallback.model}` : "") : fallback ? `Uses ${fallback.model}` : "No model selected";
        row.querySelector("button").disabled = !library || i > tiers.length;
        const reset = row.querySelector(".lib-clear-role");
        if (reset) reset.hidden = !selected;
      });
    }
    updateNav() {
      for (const [id, link2] of this.links) {
        if (id === this.page) link2.setAttribute("aria-current", "page");
        else link2.removeAttribute("aria-current");
      }
      this.compact.value = this.page;
    }
    stopHealth() {
      window.clearTimeout(this.healthTimer);
      this.healthRequest?.abort();
      this.healthRequest = void 0;
    }
    coreHealth() {
      this.stopHealth();
      const controller = new AbortController();
      this.healthRequest = controller;
      const summary = h("div"), status = h("p", { class: "note", role: "status" }, "Checking Core health\u2026");
      const poll = async () => {
        try {
          const snapshots = await Promise.allSettled([
            this.api.get("/api/meta", controller.signal),
            this.api.get("/api/documents", controller.signal)
          ]);
          if (controller.signal.aborted) return;
          const [meta, documents] = snapshots.map((snapshot) => {
            if (snapshot.status === "rejected") throw snapshot.reason;
            return snapshot.value;
          });
          const health = meta.non_secret_health;
          if (!health || !Array.isArray(documents.leases)) throw new Error("Incomplete health response");
          clear(
            summary,
            h("p", {}, `Writer: ${health.writer} \xB7 Index: ${health.index} \xB7 Watcher: ${health.watcher?.status ?? "unknown"} \xB7 Vault lease: ${health.vault_lease}`),
            h("p", {}, `Active document leases: ${documents.leases.length}`),
            documents.leases.map((lease) => h("div", {}, `${lease.path} \xB7 ${lease.editor} \xB7 ${lease.dirty ? "unsaved edits" : "clean"}`))
          );
          status.textContent = `Last successful check: ${(/* @__PURE__ */ new Date()).toLocaleTimeString()}`;
        } catch (e) {
          if (controller.signal.aborted) return;
          status.textContent = (status.textContent ?? "").split(" \xB7 Refresh failed")[0] + " \xB7 Refresh failed: " + e.message;
        }
        if (!controller.signal.aborted) this.healthTimer = window.setTimeout(poll, 1e4);
      };
      void poll();
      return h("section", {}, h("h3", {}, "Core and active documents"), summary, status);
    }
    controlsPage() {
      const choice = (key, label, options) => h("label", { class: "f" }, label, h(
        "select",
        { onchange: (event) => remember(key, event.target.value) },
        options.map(([value, name]) => h("option", { value, selected: preference(key, options[0][0]) === value }, name))
      ));
      return h(
        "div",
        {},
        choice("job-start", "When an ingestion job starts", [["stay", "Stay on this page"], ["activity", "Open Activity search"]]),
        choice("batch-notice", "When an observed batch finishes", [["quiet", "Keep the result in Staging"], ["on", "Also show an in-app notice"]]),
        shortcutPage(this.native, this.runCommand, this.api, this.state())
      );
    }
    findSettings() {
      const q = this.search.value.trim().toLowerCase();
      const terms = q.split(/\s+/).filter(Boolean);
      const pageMeta = {
        commands: "hotkeys obsidian shortcuts keyboard bindings alt shift workflows",
        connections: "api keys providers hosts l1 probe billing usage keychain deepinfra openai anthropic tavily brave github",
        mcp: "mcp servers geo-grapher graphs sandbox output semantic scholar playwright apify external tools integrations",
        models: "lead scribe notes clerk reviewer oracle doctor repair tts stt ocr embeddings presets voice speech",
        context: "chat behaviour send shortcut reply length stance coach answer obsidian active instructions lenses",
        review: "promotion mode staging person agent policy",
        permissions: "tool permissions allow ask deny intake",
        projects: "folders writing obsidian vault access projects sidecar",
        methods: "lenses packs reasoning stance profile methods",
        topics: "topics taxonomy organisation merge rename propose",
        profiles: "agent profiles turn budgets ceiling rate card token cost concurrency",
        health: "core health diagnostics watcher index leases vault lease"
      };
      const entries = [
        ...Array.from(this.links, ([id, link2]) => ({
          id,
          section: "Sections",
          label: link2.textContent ?? id,
          keywords: pageMeta[id] ?? ""
        })),
        { id: "models", section: "Models & services", label: "Lead model (chat role 1)", keywords: "tier 1 chat lead model", target: "lead" },
        { id: "models", section: "Models & services", label: "Scribe / Notes model (chat role 2)", keywords: "tier 2 notes scribe writing model", target: "notes" },
        { id: "models", section: "Models & services", label: "Clerk / small tasks / reviewer (chat role 3)", keywords: "tier 3 clerk reviewer small tasks", target: "role" },
        { id: "models", section: "Models & services", label: "Oracle model (independent claim review)", keywords: "oracle independent verify review", target: "oracle" },
        { id: "models", section: "Models & services", label: "Doctor model (held/failed work repair)", keywords: "doctor repair fix held failed", target: "repair" },
        { id: "models", section: "Models & services", label: "Read aloud / text to speech (TTS)", keywords: "tts voice audio speak speech", target: "tts" },
        { id: "models", section: "Models & services", label: "Speech recognition (STT)", keywords: "stt whisper microphone transcription speech", target: "stt" },
        { id: "models", section: "Models & services", label: "Semantic search / embeddings", keywords: "embeddings vectors semantic search", target: "embeddings" },
        { id: "models", section: "Models & services", label: "Document reading / OCR", keywords: "ocr vision pdf scan images", target: "ocr" },
        { id: "models", section: "Models & services", label: "Named research presets", keywords: "presets quick setup bundles", target: "preset" },
        { id: "commands", section: "Commands & shortcuts", label: "Obsidian hotkeys & browser shortcuts", keywords: "obsidian hotkeys keybindings shortcuts alt shift" },
        { id: "mcp", section: "Tools & integrations", label: "Geo-Grapher service and graphs", keywords: "geographer graphs service start stop log" },
        { id: "mcp", section: "Tools & integrations", label: "MCP servers and external tools", keywords: "mcp servers playwright semantic scholar apify calendar integrations" },
        { id: "mcp", section: "Tools & integrations", label: "Sandbox output permissions", keywords: "sandbox execution scripts workbench output" },
        { id: "projects", section: "Project access", label: "Folder permissions and Obsidian project access", keywords: "obsidian folders write access projects sidecar" },
        { id: "review", section: "Review & promotion", label: "Who can promote sources?", keywords: "promotion mode staging person agent" },
        { id: "context", section: "Chat behaviour", label: "Send shortcut and response length", keywords: "enter ctrl cmd custom reply length stance coach answer" },
        { id: "context", section: "Chat behaviour", label: "View active context and session lenses", keywords: "active context instructions lenses", target: "active" },
        { id: "methods", section: "Methods & lenses", label: "Lens packs and library methods", keywords: "lenses packs stance methods profile" },
        { id: "topics", section: "Topics & organisation", label: "Library topics and taxonomy organisation", keywords: "topics propose merge rename taxonomy" },
        { id: "permissions", section: "Permissions", label: "Per-tool allow / ask / deny permissions", keywords: "permissions intake tool settings" },
        { id: "connections", section: "Providers & keys", label: "API keys, providers, hosts, L1 probe, and billing", keywords: "api keys keychain usage billing openai anthropic deepinfra" },
        { id: "profiles", section: "Agent profiles", label: "Agent profiles and turn budgets", keywords: "profiles budgets ceiling cost rate card token" },
        { id: "health", section: "Health & diagnostics", label: "Core health, diagnostics, and document leases", keywords: "health diagnostics leases writer index watcher" },
        ...Object.values(COMMANDS).map((name) => ({
          id: "commands",
          section: "Commands & shortcuts",
          label: name,
          keywords: `command shortcut hotkey obsidian ${name.toLowerCase()}`
        }))
      ];
      const found = terms.length ? entries.filter((item) => {
        const hay = `${item.section} ${item.label} ${item.keywords}`.toLowerCase();
        return terms.every((t) => hay.includes(t));
      }) : [];
      this.searchResults.hidden = !q;
      this.layoutEl.hidden = !!q;
      this.compact.hidden = !!q;
      if (!q) {
        clear(this.searchResults);
        return;
      }
      const clearSearch = () => {
        this.search.value = "";
        this.searchResults.hidden = true;
        this.layoutEl.hidden = false;
        this.compact.hidden = false;
        clear(this.searchResults);
        this.search.focus();
      };
      const grouped = /* @__PURE__ */ new Map();
      for (const item of found) {
        const list2 = grouped.get(item.section) ?? [];
        list2.push(item);
        grouped.set(item.section, list2);
      }
      const activate = (item) => () => {
        const { id, label, target } = item;
        const service = target && Object.hasOwnProperty.call(SERVICE_NAMES, target) ? target : "";
        if (service) this.expandedServices.add(service);
        this.open(id);
        if (target === "lead") this.body.querySelector('[aria-label="Choose Lead model"]')?.focus();
        if (target === "notes") this.body.querySelector('[aria-label="Choose Notes model"]')?.focus();
        if (target === "role") this.body.querySelector('[aria-label="Choose Small tasks / reviewer model"]')?.focus();
        if (target === "oracle") this.body.querySelector('.lib-role-slot-oracle button, [aria-label="Choose Oracle model"]')?.focus();
        if (target === "repair") this.body.querySelector('.lib-role-slot-repair button, [aria-label="Choose Doctor model"], [aria-label="Choose Repair model"]')?.focus();
        if (id === "commands") Array.from(this.body.querySelectorAll("strong")).find((el) => el.textContent === label)?.closest(".lib-settings-role")?.querySelector("button")?.focus();
        if (service) this.focusService = service;
        if (target === "preset" || target === "active") {
          const detail = Array.from(this.body.querySelectorAll("details")).find((d) => d.querySelector("summary")?.textContent === (target === "preset" ? "Named research presets" : "View active context"));
          if (detail) {
            detail.open = true;
            detail.querySelector("summary")?.focus();
          }
        }
      };
      clear(
        this.searchResults,
        h(
          "div",
          { class: "settings-results-head" },
          h("span", { class: "dim", role: "status" }, found.length ? `${found.length} matching setting${found.length === 1 ? "" : "s"}` : "No matching settings."),
          h("button", { type: "button", class: "ghost", onclick: clearSearch }, "Clear search")
        ),
        found.length ? [...grouped.entries()].map(([section, rows]) => h(
          "div",
          { class: "settings-results-group" },
          h("h4", {}, section),
          h(
            "div",
            { class: "settings-results-list" },
            rows.map((item) => h("button", { type: "button", class: "ghost", onclick: activate(item) }, item.label))
          )
        )) : h("p", { class: "note" }, "Try searching for a tab name, model role, Obsidian, Geo-Grapher, MCP, keys, lenses, or topics.")
      );
    }
    render() {
      this.updateNav();
      const pages = {
        commands: () => this.controlsPage(),
        models: () => this.modelsPage(),
        connections: () => this.connections(),
        mcp: () => this.mcp(),
        context: () => this.context(),
        projects: () => this.projectsPage(),
        profiles: () => this.agentProfiles(),
        review: () => this.library(false),
        health: () => h("div", {}, this.coreHealth(), this.library(true)),
        permissions: () => this.permissionsPage(),
        topics: () => {
          const host = h("div", { class: "topics" });
          void this.paintTopics(host);
          return host;
        },
        methods: () => {
          const profile = h("div"), packs = h("div", { class: "lens-packs" });
          const saved = h("div", { class: "saved-workflows" });
          void this.paintProfile(profile);
          void this.paintPacks(packs);
          void this.paintWorkflows(saved);
          return h("div", {}, profile, h("h3", {}, "Lens packs"), packs, h("h3", {}, "Saved workflows"), saved);
        }
      };
      clear(this.body, h("h2", {}, this.links.get(this.page)?.textContent ?? "Settings"), pages[this.page]());
      if (this.page === "context" || this.page === "topics") this.body.append(h("button", { class: "ghost", onclick: () => {
        this.drafts.delete(this.page);
        this.dirty = false;
        this.render();
      } }, "Discard unsaved edits"));
      this.syncState();
      this.body.scrollTop = 0;
    }
    permissionsPage() {
      const host = h("div", {}, h("p", {}, "Tool permissions for the current library. Allowing a tool does not start it or remove its budget and safety checks."));
      const status = h("p", { role: "status" });
      host.append(status);
      void this.api.get("/api/state").then((state) => {
        const names = [.../* @__PURE__ */ new Set(["intake_run", ...Object.keys(state.tool_settings ?? {})])].sort();
        for (const tool of names) {
          const select = h("select", { "aria-label": `Permission for ${tool}` }, ["ask", "allow", "deny"].map((value) => h("option", { value }, value)));
          select.value = state.tool_settings?.[tool] ?? "ask";
          select.onchange = async () => {
            select.disabled = true;
            try {
              const result = await this.api.post("/api/tool-setting", { tool, setting: select.value });
              select.value = result.tool_settings[tool];
              status.textContent = "Saved for this library.";
            } catch (error) {
              select.value = state.tool_settings?.[tool] ?? "ask";
              status.textContent = error.message;
            } finally {
              select.disabled = false;
            }
          };
          host.append(h("label", { class: "f" }, tool, select));
        }
      }).catch((error) => {
        status.textContent = error.message;
      });
      return host;
    }
    modelsPage() {
      const catalogues = h("div", { class: "model-catalogs" });
      const more = h("details", { class: "settings-more" }, h("summary", {}, "Model catalogues and qualification"));
      more.addEventListener("toggle", () => {
        if (more.open && more.childElementCount === 1) {
          more.append(catalogues, this.releaseLeadSetup());
          void this.paintModelCatalogs(catalogues);
        }
      });
      return h(
        "div",
        {},
        h("p", { class: "settings-intro" }, "Choose the models that perform each kind of work."),
        h(
          "p",
          { class: "settings-scope" },
          "Chat-model changes also update defaults used by libraries without their own choices. ",
          h("small", {}, "Service assignments remain specific to this library. Effort changes also update the shared default.")
        ),
        h("h3", {}, "Chat roles"),
        CHAT_ROLES.map(([label, job], i) => {
          return h(
            "div",
            { class: "settings-role" },
            h("div", {}, h("strong", {}, label), h("small", {}, job)),
            h("span", { class: "settings-assignment" }),
            h("button", {
              class: "ghost",
              "aria-label": `Choose ${label} model`,
              onclick: () => {
                this.dialog.close();
                this.chooseModel?.("chat", label, this.state().tiers?.[i], i);
              }
            }, "Choose"),
            h("button", { class: "ghost clear-role", onclick: async (e) => {
              const button = e.currentTarget;
              const tiers = this.state().tiers ?? [];
              const names = CHAT_ROLES.slice(i, tiers.length).map(([name]) => name).join(", ");
              if (!window.confirm("Clear these assignments: " + names + "? " + (i ? "Later roles will use the preceding model." : "No chat model will be selected.") + " Shared defaults will also change.")) return;
              button.disabled = true;
              try {
                await this.api.post("/api/tiers", { tiers: tiers.slice(0, i) });
                await this.refresh();
                this.render();
              } catch (err) {
                button.after(h("span", { role: "alert" }, err.message));
                button.disabled = false;
              }
            } }, "Clear from this role")
          );
        }),
        h("h3", {}, "Review and Doctor"),
        this.roleSlots(),
        h("h3", {}, "Supporting services"),
        h("p", { class: "settings-help" }, "Expand a service to choose its model or check its configuration."),
        this.serviceModels(),
        more,
        researchSetups(this.api, this.state, this.refresh)
      );
    }
    /** The Oracle and Doctor slots: models apart from the Lead that review claims and repair held work. With no
     *  oracle assigned, offering claims are held for a person. Right-click a slot to empty it. */
    roleSlots() {
      const NAMES = {
        oracle: ["Oracle", "Reviews claims apart from the Lead"],
        repair: ["Doctor", "Proposes fixes for held or failed work"]
      };
      const host = h("div", { class: "role-slots" }, h("p", { class: "dim" }, "Loading\u2026"));
      const paint = async () => {
        try {
          const out = await this.api.get("/api/role-slots");
          clear(host, out.slots.map((s) => {
            const [label, job] = NAMES[s.role] ?? [s.role, ""];
            const assignment = s.assigned ? `${s.route.model} \xB7 ${providerLabel(s.route.host_id)}` : "Not assigned";
            const q = s.assigned ? s.qualification?.fresh ? "qualified" : "not qualified yet: its tasks queue until it is" : "";
            const ind = s.independence?.status;
            const independence = ind === "same_model" ? "Same model as the Lead: a review by it is not independent." : ind === "independent" ? "Differs from the Lead's model." : "";
            const none = !s.assigned && s.role === "oracle" ? "With none assigned, offering claims are held for a person." : "";
            const row = h(
              "div",
              {
                class: `settings-role role-slot role-slot-${s.role}`,
                title: s.assigned ? "Right-click to empty this slot" : "",
                oncontextmenu: async (e) => {
                  if (!s.assigned) return;
                  e.preventDefault();
                  await this.api.post("/api/routes/role", { role: s.role, route: null });
                  await paint();
                }
              },
              h("div", {}, h("strong", {}, label), h("small", {}, job)),
              h("span", { class: "settings-assignment" }, assignment),
              h("button", {
                class: "ghost",
                "aria-label": `Choose ${label} model`,
                onclick: () => {
                  this.dialog.close();
                  this.chooseModel?.(s.role, label, s.assigned ? { provider: s.route.host_id, model: s.route.model } : void 0);
                }
              }, "Choose"),
              h("small", { class: "note role-slot-note" }, [q, independence, none].filter(Boolean).join(" \xB7 "))
            );
            if (s.assigned) {
              const effortId = this.fieldId(`effort-${s.role}`);
              const effortNote = h("small", { class: "note inline" }, s.reasoning_effort_from_model ? "Set for this model under [reasoning.models] in the vault's config." : "How long it may think before answering; a change asks for its work-role probes again.");
              const select = h(
                "select",
                {
                  id: effortId,
                  "aria-label": `${label} reasoning effort`,
                  disabled: Boolean(s.reasoning_effort_from_model),
                  onchange: async (e) => {
                    try {
                      await this.api.post(
                        "/api/role-slots/effort",
                        { role: s.role, effort: e.currentTarget.value }
                      );
                      await paint();
                    } catch (err) {
                      effortNote.textContent = err.message;
                      effortNote.className = cls("note inline err");
                    }
                  }
                },
                h("option", { value: "" }, "model default"),
                (s.reasoning_efforts ?? []).map((v) => h("option", { value: v, selected: v === s.reasoning_effort }, v))
              );
              row.append(h("label", { class: "f", for: effortId }, "Reasoning effort"), select, effortNote);
            }
            if (s.work_evidence && !s.work_evidence.current) {
              const status = h(
                "small",
                { class: "note inline err role-slot-work" },
                "Work tickets will not start with it yet: its work-role probes need to run again."
              );
              const confirmBox = h("div", {});
              const run = async (checkpointId = "") => {
                status.textContent = "Running three work-role probes\u2026";
                status.className = cls("note inline role-slot-work");
                try {
                  const res = await this.api.post("/api/role-slots/probe", { role: s.role, checkpoint_id: checkpointId });
                  status.textContent = res.passed ? "Work-role probes passed; work tickets can use it." : `Work-role probes did not pass (${res.diagnosis || "see the qualification record"}).`;
                  status.className = cls(`note inline ${res.passed ? "ok" : "err"} role-slot-work`);
                  clear(confirmBox);
                  if (res.passed) await paint();
                } catch (e) {
                  const body = e.body ?? {};
                  const checkpoint = body.checkpoint_record;
                  if (checkpoint?.id) {
                    status.textContent = "Approve the paid probes to run them.";
                    clear(confirmBox, h(
                      "div",
                      { class: "confirm" },
                      `This makes three small paid requests to ${s.route.model} and records the results.`,
                      h(
                        "div",
                        { class: "row2" },
                        h("button", { class: "ghost", onclick: () => clear(confirmBox) }, "Cancel"),
                        h("button", { class: "primary", onclick: async () => {
                          await this.api.post("/api/checkpoints/resolve", { id: checkpoint.id, choice: "approve" });
                          await run(checkpoint.id);
                        } }, "Approve probes")
                      )
                    ));
                  } else {
                    status.textContent = e.message;
                    status.className = cls("note inline err role-slot-work");
                  }
                }
              };
              row.append(status, h("button", {
                class: "ghost",
                "aria-label": `Run ${label} work-role probes`,
                onclick: () => void run()
              }, "Run work-role probes"), confirmBox);
            }
            return row;
          }));
        } catch (e) {
          clear(host, h("p", { role: "alert" }, e.message));
        }
      };
      void paint();
      return host;
    }
    // -- page 1 --------------------------------------------------------------
    connections() {
      const keys = this.state().keys ?? [];
      if (this.manageKeys) {
        return h(
          "div",
          {},
          h("p", {}, "Keys are kept in Obsidian's secret storage, never in the vault or the plugin's data."),
          keys.filter((k) => k.needed).map((k) => h(
            "div",
            { class: "srv" },
            h("span", { class: `dot ${k.saved ? "" : "nokey"}` }),
            `${PROVIDERS[k.provider] ?? k.provider}: `,
            k.saved ? `\u2022\u2022\u2022\u2022 ${k.last4}` : "no key"
          )),
          h("div", { class: "row2" }, h(
            "button",
            { class: "primary", onclick: () => {
              this.dialog.close();
              this.manageKeys?.();
            } },
            "Choose keys in the plugin's settings"
          )),
          h("p", { class: "note" }, "After changing a key, the plugin restarts the core so it takes effect."),
          this.hostRegistry()
        );
      }
      const LABELS = {
        ...PROVIDERS,
        tavily: "Tavily (web search)",
        brave: "Brave Search (web search)",
        github: "GitHub (repository intake)"
      };
      const select = h(
        "select",
        { id: this.fieldId("lib-provider") },
        Object.entries(LABELS).map(([id, label]) => h("option", { value: id }, label))
      );
      const input = h("input", { type: "password", id: this.fieldId("lib-key"), autocomplete: "off", placeholder: "Paste a key" });
      const status = h("span", { class: "note inline", role: "status" });
      const confirmBox = h("div");
      const save = h("button", { class: "primary" }, "Save key");
      const remove = h("button", { class: "ghost" }, "Remove key");
      const usageBox = h("div", { class: "usage" });
      const checkUsage = h("button", { class: "ghost", onclick: async () => {
        clear(usageBox, h("p", { class: "dim" }, "Checking\u2026"));
        let out;
        try {
          out = await this.api.get(`/api/usage?provider=${select.value}`);
        } catch (e) {
          out = { ok: false, error: e.message };
        }
        const link2 = out.dashboard ? h(
          "a",
          { href: out.dashboard, target: "_blank", rel: "noreferrer noopener" },
          out.ok && out.balance !== void 0 ? "Full billing details \u2197" : "View on the provider's site \u2197"
        ) : null;
        if (out.ok && out.balance !== void 0) {
          const label = typeof out.amount_owed_usd === "number" && out.amount_owed_usd > 0 ? `Amount owed: $${out.amount_owed_usd}` : `Available credit: $${typeof out.credit_remaining_usd === "number" ? out.credit_remaining_usd : out.balance}`;
          clear(
            usageBox,
            h(
              "p",
              {},
              `${label}${out.currency ? ` ${out.currency}` : ""}`,
              out.suspended ? h("strong", {}, " \xB7 account suspended") : null,
              out.billing_type ? h("span", { class: "dim" }, ` \xB7 ${out.billing_type}`) : null
            ),
            h("p", { class: "note" }, "DeepInfra billing checklist (negative Stripe balance normalized to available credit). ", link2)
          );
        } else {
          clear(usageBox, h("p", { class: "dim" }, out.error || "Usage isn't available here for this provider."), link2);
        }
      } }, "Check usage");
      const show = () => {
        const k = keys.find((x) => x.provider === select.value) ?? {};
        clear(confirmBox);
        clear(usageBox);
        if (!k.needed) {
          input.disabled = true;
          save.hidden = true;
          remove.hidden = true;
          checkUsage.hidden = true;
          status.textContent = "No key needed. The local server must be running.";
          return;
        }
        input.disabled = false;
        save.hidden = false;
        checkUsage.hidden = ["tavily", "brave", "github"].includes(select.value);
        remove.hidden = !k.saved;
        save.textContent = k.saved ? "Overwrite key" : "Save key";
        input.placeholder = k.saved ? `\u2022\u2022\u2022\u2022 ${k.last4} \xB7 ${k.source === "host" ? "from Obsidian" : "saved"}` : "Paste a key";
        status.textContent = "";
      };
      const submit = async (overwrite) => {
        status.textContent = "Saving and testing\u2026";
        try {
          const out = await this.api.post("/api/keys", { provider: select.value, key: input.value, overwrite });
          input.value = "";
          status.textContent = out.check?.ok ? out.check.status : `Saved, but the provider said: ${out.check?.error ?? "no answer"}`;
          status.className = cls(`note inline ${out.check?.ok ? "ok" : "err"}`);
          await this.refresh();
          keys.splice(0, keys.length, ...this.state().keys ?? []);
          const msg = status.textContent;
          show();
          status.textContent = msg;
        } catch (e) {
          if (e instanceof ApiError && e.status === 409 && e.body.confirm) {
            clear(confirmBox, h(
              "div",
              { class: "confirm" },
              String(e.body.confirm),
              h(
                "div",
                { class: "row2" },
                h("button", { class: "ghost", onclick: () => clear(confirmBox) }, "Cancel"),
                h("button", { class: "primary", onclick: () => submit(true) }, "Overwrite")
              )
            ));
            status.textContent = "";
          } else {
            status.textContent = e.message;
            status.className = cls("note inline err");
          }
        }
      };
      save.onclick = () => submit(false);
      remove.onclick = () => clear(confirmBox, h(
        "div",
        { class: "confirm" },
        `Remove the saved ${LABELS[select.value]} key? It can't be recovered from here.`,
        h(
          "div",
          { class: "row2" },
          h("button", { class: "ghost", onclick: () => clear(confirmBox) }, "Cancel"),
          h("button", { class: "primary", onclick: async () => {
            await this.api.post("/api/keys/remove", { provider: select.value, confirm: true });
            await this.refresh();
            keys.splice(0, keys.length, ...this.state().keys ?? []);
            show();
          } }, "Remove")
        )
      ));
      select.onchange = show;
      input.onkeydown = (e) => {
        if (e.key === "Enter") submit(false);
      };
      const keyMigration = h("div");
      if (this.state().key_backend === "config file" || this.state().key_migration_pending) {
        const migrationStatus = h("span", { class: "note inline", role: "status" });
        const migrate = h("button", { class: "ghost", onclick: () => clear(
          keyMigration,
          h(
            "div",
            { class: "confirm" },
            "Move the saved fallback-file credentials into this computer's operating-system keychain? No key value is displayed or sent back to this page.",
            h(
              "div",
              { class: "row2" },
              h("button", { class: "ghost", onclick: () => {
                this.render();
              } }, "Cancel"),
              h("button", { class: "primary", onclick: async () => {
                migrationStatus.textContent = "Migrating\u2026";
                try {
                  const out = await this.api.post("/api/keys/migrate", { confirm: true });
                  await this.refresh();
                  if (out.available === false) {
                    migrationStatus.textContent = String(out.detail ?? "No operating-system keychain is available yet.");
                    migrationStatus.className = cls("note inline err");
                  } else if (out.fallback_retained) {
                    migrationStatus.textContent = String(out.detail ?? "Migrated, but the old fallback file remains.");
                    migrationStatus.className = cls("note inline err");
                  } else {
                    migrationStatus.textContent = out.already_secure ? "Keys are already in the operating-system keychain." : "Saved keys moved to the operating-system keychain.";
                    migrationStatus.className = cls("note inline ok");
                  }
                } catch (e) {
                  migrationStatus.textContent = e.message;
                  migrationStatus.className = cls("note inline err");
                }
              } }, "Migrate")
            )
          )
        ) }, "Move fallback keys to keychain");
        clear(
          keyMigration,
          h(
            "p",
            { class: "note" },
            this.state().key_migration_pending ? "A protected fallback key file from an earlier installation still needs explicit migration into this computer's keychain." : "This installation is using the protected file fallback. Once the operating-system keychain is available, move saved keys explicitly."
          ),
          h("div", { class: "row2" }, migrate, migrationStatus)
        );
      }
      const page = h(
        "div",
        {},
        h("label", { class: "f", for: this.fieldId("lib-provider") }, "Provider"),
        select,
        h("label", { class: "f", for: this.fieldId("lib-key") }, "Connect API key"),
        input,
        h("div", { class: "row2" }, save, remove, status),
        confirmBox,
        h(
          "p",
          { class: "note" },
          `Keys are kept by the core (${this.state().key_backend ?? "securely"}), never in the vault. `,
          "They never come back to this page: only whether one is saved, and its last four characters."
        ),
        keyMigration,
        h("label", { class: "f" }, "Usage & billing"),
        h("div", { class: "row2" }, checkUsage),
        usageBox,
        this.hostRegistry()
      );
      show();
      return page;
    }
    /** The chosen profile narrows an agent; it cannot expand a person's tools
     * or silently change its route.  Keeping the selector beside hosts makes
     * the connection between a model choice and its policy visible. */
    agentProfiles() {
      const root = h("section", { class: "agent-profiles" }, h("p", { class: "dim" }, "Loading agent profiles\u2026"));
      const reload = async () => {
        try {
          const out = await this.api.get("/api/profiles");
          const profiles = out.profiles ?? [];
          const selected = String(out.selected ?? this.state().agent_profile ?? "lead");
          const status = h("span", { class: "note inline", role: "status" });
          const select = h("select", { "aria-label": "Agent profile" }, profiles.map((profile) => h(
            "option",
            { value: String(profile.id), selected: String(profile.id) === selected },
            `${profile.id} r${profile.revision ?? 1} \xB7 ${profile.role} \xB7 ${profile.permission_ceiling}`
          )));
          select.onchange = async () => {
            status.textContent = "Applying profile\u2026";
            try {
              await this.api.post("/api/agent-profile", { id: select.value });
              await this.refresh();
              status.textContent = "Applied to subsequent agent turns.";
              status.className = cls("note inline ok");
            } catch (e) {
              select.value = selected;
              status.textContent = e.message;
              status.className = cls("note inline err");
            }
          };
          const active = out.active ?? {};
          const editor = h("div", { class: "profile-editor" });
          const split = (value) => value.split(",").map((part) => part.trim()).filter(Boolean);
          const showEditor = (base, creating = false) => {
            const route = base.route_policy ?? {};
            const rates = route.rate_card ?? {};
            const id = h("input", {
              type: "text",
              value: creating ? "" : String(base.id ?? ""),
              placeholder: "profile id",
              "aria-label": "Profile id"
            });
            const role = h("input", {
              type: "text",
              value: String(base.role ?? "lead"),
              "aria-label": "Profile role"
            });
            const routeSlots = ["lead", "scribe", "clerk", "research_helper"];
            const bindingRole = h(
              "select",
              { "aria-label": "Model route slot" },
              routeSlots.map((value) => h(
                "option",
                {
                  value,
                  selected: value === String(route.binding_role ?? (routeSlots.includes(base.role) ? base.role : "lead"))
                },
                value.replace(/_/g, " ")
              ))
            );
            const ceiling = h(
              "select",
              { "aria-label": "Permission ceiling" },
              ["consult", "contribute", "curate"].map((value) => h("option", {
                value,
                selected: value === String(base.permission_ceiling ?? "contribute")
              }, value))
            );
            const qualification = h(
              "select",
              { "aria-label": "Required qualification" },
              ["experimental", "screened", "verified_local", "verified_release"].map((value) => h("option", {
                value,
                selected: value === String(base.required_qualification ?? "screened")
              }, value))
            );
            const bundles = h("input", {
              type: "text",
              value: (base.allowed_bundles ?? []).join(", "),
              placeholder: "session, research",
              "aria-label": "Allowed tool bundles"
            });
            const hosts = h("input", {
              type: "text",
              value: (route.host_ids ?? []).join(", "),
              placeholder: "optional host ids",
              "aria-label": "Allowed host ids"
            });
            const providers = h("input", {
              type: "text",
              value: (route.providers ?? []).join(", "),
              placeholder: "optional legacy providers",
              "aria-label": "Allowed legacy providers"
            });
            const models = h("input", {
              type: "text",
              value: (route.model_ids ?? []).join(", "),
              placeholder: "optional model ids",
              "aria-label": "Allowed model ids"
            });
            const validation = h("input", {
              type: "text",
              value: (base.validation_rules ?? []).join(", "),
              placeholder: "grounded, cite evidence",
              "aria-label": "Validation focus rules"
            });
            const token2 = h("input", {
              type: "number",
              min: 0,
              value: String(base.token_budget ?? 0),
              "aria-label": "Token budget per agent turn"
            });
            const output = h("input", {
              type: "number",
              min: 1,
              value: String(base.output_budget ?? 4096),
              "aria-label": "Maximum output tokens"
            });
            const cost = h("input", {
              type: "number",
              min: 0,
              step: "0.01",
              value: String(base.cost_budget_usd ?? 0),
              "aria-label": "Cost budget USD per agent turn"
            });
            const seconds = h("input", {
              type: "number",
              min: 0,
              value: String(base.time_budget_seconds ?? 0),
              "aria-label": "Time budget seconds"
            });
            const concurrent = h("input", {
              type: "number",
              min: 1,
              max: 32,
              value: String(base.concurrency_limit ?? 1),
              "aria-label": "Concurrent runs"
            });
            const inputRate = h("input", {
              type: "number",
              min: 0,
              step: "0.001",
              value: String(rates.input_per_1m ?? rates.price_input_per_1m ?? ""),
              placeholder: "input $/1M",
              "aria-label": "Input USD per million tokens"
            });
            const outputRate = h("input", {
              type: "number",
              min: 0,
              step: "0.001",
              value: String(rates.output_per_1m ?? rates.price_output_per_1m ?? ""),
              placeholder: "output $/1M",
              "aria-label": "Output USD per million tokens"
            });
            const retry = h("select", { "aria-label": "Retry policy" }, ["bounded", "none"].map((value) => h("option", { value, selected: value === String(base.retry_policy ?? "bounded") }, value)));
            const failover = h("select", { "aria-label": "Failover policy" }, ["ask", "never"].map((value) => h("option", { value, selected: value === String(base.failover_policy ?? "ask") }, value)));
            const editorStatus = h("span", { class: "note inline", role: "status" });
            const save = async () => {
              const rateCard = {};
              if (inputRate.value.trim() || outputRate.value.trim()) {
                rateCard.input_per_1m = Number(inputRate.value || 0);
                rateCard.output_per_1m = Number(outputRate.value || 0);
              }
              const profile = {
                ...base,
                id: id.value.trim(),
                role: role.value.trim(),
                permission_ceiling: ceiling.value,
                required_qualification: qualification.value,
                allowed_bundles: split(bundles.value),
                token_budget: Number(token2.value || 0),
                output_budget: Number(output.value || 4096),
                cost_budget_usd: Number(cost.value || 0),
                time_budget_seconds: Number(seconds.value || 0),
                concurrency_limit: Number(concurrent.value || 1),
                retry_policy: retry.value,
                failover_policy: failover.value,
                validation_rules: split(validation.value),
                route_policy: {
                  ...route,
                  host_ids: split(hosts.value),
                  model_ids: split(models.value),
                  binding_role: bindingRole.value,
                  providers: split(providers.value),
                  ...Object.keys(rateCard).length ? { rate_card: rateCard } : {}
                }
              };
              editorStatus.textContent = "Saving profile\u2026";
              try {
                await this.api.post("/api/profiles", { profile });
                editorStatus.textContent = "Saved as a new profile revision.";
                editorStatus.className = cls("note inline ok");
                await reload();
              } catch (e) {
                editorStatus.textContent = e.message;
                editorStatus.className = cls("note inline err");
              }
            };
            clear(
              editor,
              h(
                "div",
                { class: "confirm" },
                h("strong", {}, creating ? "New agent profile" : `Edit ${base.id}`),
                h("div", { class: "row2 tight" }, id, role, ceiling, qualification),
                h("label", { class: "f" }, "Use the model assigned to this route slot"),
                bindingRole,
                h("label", { class: "f" }, "Tool bundles (comma-separated)"),
                bundles,
                h("label", { class: "f" }, "Route allow-lists (blank means unrestricted)"),
                h("div", { class: "row2 tight" }, hosts, providers, models),
                h("label", { class: "f" }, "Validation focus (comma-separated, guidance only; platform gates still apply)"),
                validation,
                h("label", { class: "f" }, "Turn budgets"),
                h("div", { class: "row2 tight" }, token2, output, cost, seconds, concurrent),
                h("p", { class: "note" }, "A non-zero cost cap needs both rate fields; otherwise Core refuses before a paid provider call."),
                h("div", { class: "row2 tight" }, inputRate, outputRate, retry, failover),
                h(
                  "div",
                  { class: "row2" },
                  h("button", { class: "ghost", onclick: () => clear(editor) }, "Cancel"),
                  h("button", { class: "primary", onclick: () => void save() }, "Save profile"),
                  editorStatus
                )
              )
            );
          };
          const chosen = profiles.find((profile) => String(profile.id) === selected) ?? profiles[0] ?? {};
          const history = h("div", { class: "profile-history" });
          const showHistory = async () => {
            try {
              const out2 = await this.api.get(`/api/profiles/history?id=${encodeURIComponent(String(chosen.id ?? ""))}`);
              const rows = out2.history ?? [];
              clear(history, rows.length ? h(
                "div",
                { class: "confirm" },
                h("strong", {}, "Saved profile revisions"),
                rows.slice(0, 12).map((row) => h(
                  "p",
                  { class: "note" },
                  `r${row.revision ?? row.profile?.revision ?? "?"} \xB7 ${String(row.at ?? "").replace("T", " ").slice(0, 19)} \xB7 ${row.profile?.role ?? ""}, ${row.profile?.permission_ceiling ?? ""}, output ${row.profile?.output_budget ?? ""}`
                )),
                h("button", { class: "ghost", onclick: () => clear(history) }, "Hide history")
              ) : h("p", { class: "note" }, "No vault-specific revisions yet. Editing a shipped default creates revision 2."));
            } catch (e) {
              clear(history, h("p", { class: "error" }, e.message));
            }
          };
          clear(
            root,
            h("label", { class: "f" }, "Agent profile"),
            h(
              "div",
              { class: "row2 tight" },
              select,
              h("button", { class: "ghost", onclick: () => showEditor(chosen) }, "Edit\u2026"),
              h("button", { class: "ghost", onclick: () => showEditor({
                id: "",
                role: "research_helper",
                permission_ceiling: "consult",
                required_qualification: "screened",
                allowed_bundles: ["read"],
                route_policy: {},
                output_budget: 1024,
                retry_policy: "bounded",
                failover_policy: "ask",
                concurrency_limit: 1
              }, true) }, "New\u2026"),
              h("button", { class: "ghost", onclick: () => void showHistory() }, "History\u2026"),
              status
            ),
            h("p", { class: "note" }, "Profiles set tool bundles, permission ceilings, route allow-lists, budgets and concurrency. They narrow the selected agent only; they never grant it a new host or bypass a checkpoint."),
            Object.keys(active).length ? h("p", { class: "note" }, `Active profile runs: ${Object.entries(active).map(([id, n]) => `${id} (${n})`).join(", ")}.`) : null,
            editor,
            history
          );
        } catch (e) {
          clear(root, h("p", { class: "error" }, e.message));
        }
      };
      void reload();
      return root;
    }
    /** Project access - off by default, folders a person chooses, each
     *  with its librarian-app/ sidecar. The core refuses project tools while it is off; this
     *  page is where a person turns it on, never the model. */
    projectsPage() {
      const host = h("div", {}, h("p", { class: "dim" }, "Loading\u2026"));
      const status = h("span", { class: "note inline", role: "status" });
      const paint = (data) => {
        const toggle = h("input", {
          type: "checkbox",
          id: this.fieldId("lib-projects-on"),
          checked: !!data.enabled,
          onchange: async (e) => {
            await changePermission(e, "/api/projects/enable", { enabled: e.target.checked }, !!data.enabled);
          }
        });
        const changePermission = async (event, url, body, previous, done = "") => {
          const box = event.currentTarget;
          box.disabled = true;
          try {
            paint(await this.api.post(url, body));
            status.textContent = done;
          } catch (err) {
            box.checked = previous;
            try {
              paint(await this.api.get("/api/projects"));
              status.textContent = "Change failed. Showing current permissions. " + err.message;
            } catch {
              status.textContent = "Could not verify permissions. Showing last confirmed value.";
            }
          } finally {
            box.disabled = false;
          }
        };
        const path = h("input", {
          type: "text",
          class: "f",
          id: this.fieldId("lib-project-path"),
          placeholder: "Full path to the project folder, e.g. D:\\code\\my-app"
        });
        const project = h("input", {
          type: "text",
          "aria-label": "Project note",
          placeholder: "Its Project note's name (optional)"
        });
        const act = (url, body, done = "") => async () => {
          status.textContent = "";
          try {
            const out = await this.api.post(url, body);
            paint(out);
            if (done) status.textContent = done;
          } catch (err) {
            status.textContent = err.message;
          }
        };
        clear(
          host,
          h("label", { class: "opt" }, toggle, h(
            "span",
            {},
            h("strong", {}, "Enable project access"),
            " ",
            h("small", {}, "Off by default. While off, no project folder is read and the librarian's project tools are unavailable - checked by the core, not only this page.")
          )),
          h("label", { class: "f" }, "Project folders"),
          (data.roots ?? []).length ? data.roots.map((r) => h(
            "div",
            { class: "srv project-root" },
            h("span", { class: `dot ${r.exists ? "" : "off"}` }),
            h(
              "span",
              {},
              h("code", {}, r.path),
              h("span", { class: "dim" }, [
                r.project ? ` \xB7 ${r.project}` : " \xB7 no Project note linked",
                ` \xB7 librarian-app/ ${r.scaffold?.state ?? "?"}`,
                r.last_scan ? ` \xB7 scanned ${String(r.last_scan.at).slice(0, 10)} at ${String(r.last_scan.revision).slice(0, 10)} (${r.last_scan.components} components)` : " \xB7 not scanned",
                r.exists ? "" : " \xB7 moved or gone: add it again"
              ].join(""))
            ),
            data.enabled && r.exists ? h("button", { class: "ghost", onclick: act("/api/projects/scan", { id: r.id }, "Scanned.") }, "Scan") : null,
            h(
              "label",
              { class: "inline project-writes", title: "Separate from reading: the librarian may then propose one change at a time (a snippet replaced or a new file), shown as a diff; you approve each one, and each is logged with a backup in librarian-app/logs/." },
              h("input", {
                type: "checkbox",
                checked: !!r.writes,
                "aria-label": `Allow edits in ${r.path}`,
                disabled: r.access === "read_only",
                onchange: (e) => changePermission(
                  e,
                  "/api/projects/writes",
                  { id: r.id, allowed: e.target.checked },
                  !!r.writes,
                  e.target.checked ? "Edits allowed: each one is still asked." : "Edits withdrawn."
                )
              }),
              " Allow edits",
              // A third rule sits under the two settings (enable, allow edits): a folder added while folder
              // review (Geo-Grapher) is on is an attached source and stays read-only. Say so, not at the click.
              r.access === "read_only" ? h(
                "span",
                { class: "dim" },
                " (read-only: it was added while folder review is on, so it is an attached source)"
              ) : null
            ),
            h("button", { class: "ghost", onclick: act("/api/projects/remove", { id: r.id }) }, "Remove this project")
          )) : h("p", { class: "dim" }, "No project folders yet."),
          h("label", { class: "f", for: this.fieldId("lib-project-path") }, "Add a project folder"),
          path,
          h(
            "div",
            { class: "row2 tight" },
            project,
            h("button", { class: "primary", onclick: () => act(
              "/api/projects/add",
              { path: path.value.trim(), project: project.value.trim() },
              "Added: its librarian-app/ is ready."
            )() }, "Add"),
            status
          ),
          h("p", { class: "note" }, "Adding a folder creates librarian-app/ inside it (manifest, README, data, information, sessions, applications, index, logs), never overwriting a file already there, and never touching the project's own .gitignore. The librarian reads the project. It changes a project file only in a folder where you ticked Allow edits, and asks you before every change, whatever the permission mode; each change is logged with a backup in librarian-app/logs/ so it can be undone.")
        );
      };
      this.api.get("/api/projects").then(paint).catch((e) => clear(host, h("p", { class: "error" }, e.message)));
      return host;
    }
    /** Slot 6 (R17, SM-8): what embedding the library takes before anything is sent, a
     *  person's own start, the lexical-vs-hybrid measurement, and the intents a person turns
     *  vectors on for after reading it. */
    embeddingsBlock(s, reload) {
      const status = h("span", { class: "note inline", role: "status" });
      const confirm2 = h("div");
      const est = s.estimate ?? {};
      const local = h("button", {
        class: "ghost",
        title: "A small static model on this machine: no key, no cost",
        onclick: async () => {
          await this.api.post("/api/services", { slot: "embeddings", provider: "model2vec", model: "minishlab/potion-base-8M" });
          reload();
        }
      }, "Use a local model");
      const embedAll = h("button", { class: "primary", onclick: () => clear(confirm2, h(
        "div",
        { class: "confirm" },
        `This embeds ${est.chunks} text chunks (about ${est.tokens_est} tokens) with ${s.spec}` + (s.hosted ? est.cost_est_usd !== void 0 ? `, about $${est.cost_est_usd}.` : ". Its price is unknown here: see the provider's page." : ", on this machine."),
        h(
          "div",
          { class: "row2" },
          h("button", { class: "ghost", onclick: () => clear(confirm2) }, "Cancel"),
          h("button", { class: "primary", onclick: async () => {
            clear(confirm2);
            status.textContent = "Embedding\u2026";
            try {
              const out = await this.api.tool("embed_index", {});
              if (out.error) throw new Error(String(out.detail ?? out.error));
              reload();
            } catch (e) {
              status.textContent = e.message;
            }
          } }, "Embed")
        )
      )) }, "Embed the library");
      const measure = h("button", { class: "ghost", onclick: async () => {
        status.textContent = "Measuring lexical against hybrid on this library's questions\u2026";
        try {
          const out = await this.api.tool("evaluate", { compare_vectors: true });
          if (out.error) throw new Error(String(out.detail ?? out.error));
          reload();
        } catch (e) {
          status.textContent = e.message;
        }
      } }, "Measure (lexical vs hybrid)");
      const vectorIntents = new Set(s.vector_intents ?? []);
      const rows = Object.entries(s.comparison?.by_intent ?? {});
      const table2 = rows.length ? h(
        "table",
        { class: "compare" },
        h("tr", {}, ["intent", "questions", "lexical hit", "hybrid hit", "\u0394", "use vectors"].map((t) => h("th", {}, t))),
        rows.map(([intent, r]) => h(
          "tr",
          {},
          h("td", {}, intent),
          h("td", {}, String(r.n)),
          h("td", {}, String(r.lexical_hit)),
          h("td", {}, String(r.hybrid_hit)),
          h("td", { class: r.delta_hit > 0 ? "ok" : r.delta_hit < 0 ? "err" : "" }, String(r.delta_hit)),
          h("td", {}, h("input", {
            type: "checkbox",
            checked: vectorIntents.has(intent),
            "aria-label": `use vectors for ${intent}`,
            onchange: (e) => {
              if (e.target.checked) vectorIntents.add(intent);
              else vectorIntents.delete(intent);
            }
          }))
        ))
      ) : null;
      const save = rows.length ? h("button", { class: "ghost", onclick: async () => {
        await this.api.post("/api/services/vector_intents", { intents: [...vectorIntents] });
        reload();
      } }, "Save intents") : null;
      return h(
        "div",
        { class: "embeddings" },
        s.model ? h("p", { class: "dim" }, `${s.embedded ?? 0} of ${s.chunks ?? 0} text chunks embedded` + (s.vector_intents?.length ? ` \xB7 vectors used for: ${s.vector_intents.join(", ")}` : " \xB7 vectors used for no intent yet")) : null,
        s.representation_stale ? h("p", { class: "note locked" }, "Embedding representation changed; existing vectors are not used. Choose Embed all to build the reviewed representation.") : null,
        h("div", { class: "row2 tight" }, local, s.model && est.chunks ? embedAll : null, s.model ? measure : null, status),
        confirm2,
        table2,
        save,
        s.comparison ? h("p", { class: "note" }, `Measured ${String(s.comparison.at ?? "").slice(0, 10)} on ${s.comparison.questions} questions; vectors joined ${s.comparison.vectors_contributed} answers. Turn them on only where they help.`) : null
      );
    }
    /** Service models, slots 4-7 - each one kind of job with its
     *  own request format, chosen with the same tile as the chat models and kept with this
     *  library. Test makes one small real call. */
    serviceModels() {
      const host = h("div", { class: "services" }, h("p", { class: "dim" }, "Loading\u2026"));
      void (async () => {
        let out;
        try {
          out = await this.api.get("/api/services");
        } catch (e) {
          clear(host, h("p", { class: "error" }, e.message));
          return;
        }
        clear(
          host,
          (out.slots ?? []).sort((a, b) => Object.keys(SERVICE_NAMES).indexOf(a.slot) - Object.keys(SERVICE_NAMES).indexOf(b.slot)).map((s) => {
            const status = h("span", { class: "note inline", role: "status" });
            const current = s.model ? `${s.model} \xB7 ${providerLabel(s.provider)}${s.default ? " (default)" : ""}` : s.built ? "none chosen" : "planned";
            const contract = s.adapter && typeof s.adapter === "object" ? s.adapter : {};
            const contractLabel = !s.model ? "" : contract.adapter?.id ? ` \xB7 ${String(contract.adapter.id).replace(/_/g, " ")} \xB7 ${contract.status ?? "unreviewed"}` : " \xB7 no reviewed service contract";
            const clearService = async () => {
              try {
                await this.api.post("/api/services", { slot: s.slot, provider: "", model: "" });
                this.render();
              } catch (err) {
                status.textContent = err.message;
              }
            };
            const test = async (event) => {
              const button = event.currentTarget;
              if (button.disabled) return;
              button.disabled = true;
              status.className = cls("note inline");
              status.textContent = "Testing: one small call\u2026";
              try {
                const t = await this.api.post("/api/services/test", { slot: s.slot });
                status.textContent = t.summary ?? (t.ok ? `Works: it read \u201C${t.read}\u201D.` : `Not working: ${t.error ?? `it read \u201C${t.read}\u201D`}`);
                if (t.ok && t.audio) void new Audio(t.audio).play().catch(() => void 0);
                status.className = cls(`note inline ${t.ok ? "ok" : "err"}`);
              } catch (e) {
                status.textContent = e.message;
              } finally {
                button.disabled = false;
              }
            };
            return h(
              "details",
              {
                class: `settings-service slot-${s.slot}`,
                open: this.expandedServices.has(s.slot),
                ontoggle: (e) => {
                  const row = e.currentTarget;
                  if (row.isConnected) {
                    if (row.open) this.expandedServices.add(s.slot);
                    else this.expandedServices.delete(s.slot);
                  }
                },
                title: s.built && s.model ? "Right-click to empty this slot" : "",
                oncontextmenu: async (e) => {
                  if (!s.built || !s.model) return;
                  e.preventDefault();
                  try {
                    await this.api.post("/api/services", { slot: s.slot, provider: "", model: "" });
                    this.render();
                  } catch (err) {
                    status.textContent = err.message;
                  }
                }
              },
              h("summary", {}, h("strong", {}, SERVICE_NAMES[s.slot] ?? s.label), h("small", {}, s.job)),
              h(
                "div",
                { class: "settings-service-body" },
                h(
                  "span",
                  {},
                  h("strong", {}, s.label),
                  ` \xB7 ${current}`,
                  h("span", { class: "dim" }, ` \xB7 ${s.job}`),
                  contractLabel ? h("span", { class: "dim" }, contractLabel) : null,
                  s.route_status === "unavailable" ? h("span", { class: "note err" }, ` \xB7 ${s.route_error ?? "route unavailable"}`) : null,
                  s.cap_usd !== void 0 ? h("span", { class: "dim" }, ` \xB7 spent or held $${Number(s.spent_usd ?? 0).toFixed(2)} of its $${Number(s.cap_usd).toFixed(2)} cap`) : null
                ),
                s.built && this.chooseModel ? h("button", { class: "ghost", onclick: () => {
                  this.dialog.close();
                  this.chooseModel(s.slot, s.label, { provider: s.provider, model: s.model });
                } }, "Choose\u2026") : null,
                s.built && s.model ? h("button", { class: "ghost", onclick: test }, "Test model (one call)") : null,
                s.built && s.model ? h("button", { class: "ghost", onclick: clearService }, "Clear service model") : null,
                status,
                s.slot === "embeddings" ? this.embeddingsBlock(s, () => this.render()) : null
              )
            );
          }),
          h("p", { class: "note" }, "Each does one kind of job with its own request format, and is kept with this library. An empty slot is never filled by a chat model.")
        );
        if (this.focusService && host.isConnected) {
          host.querySelector(".lib-slot-" + this.focusService + " summary")?.focus();
          this.focusService = "";
        }
      })();
      return host;
    }
    /** Personal endpoints are configuration, not vault data.  This deliberately
     * keeps endpoint/key binding, discovery, health probes and local limits in
     * the same visible place rather than making a model infer policy from a URL. */
    hostRegistry() {
      const root = h("section", { class: "host-registry" }, h("p", { class: "dim" }, "Loading personal hosts\u2026"));
      const reload = async () => {
        try {
          const data = await this.api.get("/api/hosts");
          const hosts = data.hosts ?? [];
          clear(
            root,
            h("label", { class: "f" }, "Personal model hosts"),
            h("p", { class: "note" }, "Hosts contain endpoints and rate limits, never credentials. A custom endpoint is OpenAI-compatible; test it before assigning it to an agent profile."),
            hosts.map((row) => h("details", { class: "host-details" }, h("summary", {}, row.display_name || row.id, " \xB7 ", row.enabled ? "enabled" : "disabled"), this.hostCard(row, reload))),
            this.newHostCard(reload)
          );
        } catch (e) {
          clear(root, h("p", { class: "error" }, e.message));
        }
      };
      void reload();
      return root;
    }
    hostCard(row, reload) {
      const title = h("strong", {}, String(row.display_name ?? row.id));
      const status = h("span", { class: "note inline", role: "status" });
      const detail = row.health?.detail ? ` \xB7 ${row.health.detail}` : "";
      const health = h(
        "span",
        { class: `note inline ${row.health?.status === "ready" ? "ok" : row.health?.status === "error" ? "err" : ""}` },
        row.health?.status ? `${row.health.status}${detail}` : "not tested"
      );
      const model = h("input", { type: "text", placeholder: "Model id for test or lead selection", "aria-label": `Model on ${row.display_name ?? row.id}` });
      const defaultRole = String(this.state().agent_profile_role || this.state().agent_profile || "lead");
      const probeRoles = ["lead", "scribe", "clerk", "research_helper", "oracle", "repair"];
      const probeRoleSelect = h("select", {
        "aria-label": `L1 probe role on ${row.display_name ?? row.id}`
      }, probeRoles.map((r) => h("option", { value: r, selected: r === defaultRole }, r === "repair" ? "Doctor (repair)" : r)));
      if (!probeRoles.includes(defaultRole)) {
        probeRoleSelect.value = "lead";
      }
      const probeBtn = h(
        "button",
        { class: "ghost", onclick: () => void probe() },
        `L1 probe (${probeRoleSelect.value})`
      );
      probeRoleSelect.onchange = () => {
        probeBtn.textContent = `L1 probe (${probeRoleSelect.value})`;
      };
      const discovered = h("div", { class: "row2 tight" });
      const enabled = h("input", { type: "checkbox", checked: !!row.enabled, "aria-label": `Enable ${row.display_name ?? row.id}` });
      const name = h("input", { type: "text", value: String(row.display_name ?? ""), "aria-label": "Host display name" });
      const protocol = h(
        "select",
        { "aria-label": "Host protocol", disabled: !!row.seeded },
        h("option", { value: "openai", selected: row.protocol === "openai" }, "OpenAI-compatible"),
        h("option", { value: "anthropic", selected: row.protocol === "anthropic" }, "Anthropic")
      );
      const base = h("input", { type: "text", value: String(row.base_url ?? ""), "aria-label": "Base URL", disabled: !!row.seeded });
      const authRef = h("input", { type: "text", value: String(row.auth_ref ?? ""), "aria-label": "Credential reference", disabled: !!row.seeded });
      const timeout = h("input", { type: "number", value: String(row.timeout ?? 120), min: 1, max: 3600, "aria-label": "Timeout seconds" });
      const concurrency = h("input", { type: "number", value: String(row.concurrency_limit ?? 1), min: 1, max: 32, "aria-label": "Concurrent calls" });
      const rate = h("input", { type: "number", value: String(row.rate_limit ?? 0), min: 0, "aria-label": "Calls per minute" });
      const key = h("input", {
        type: "password",
        autocomplete: "off",
        placeholder: row.needs_key ? "Paste key for this host" : "No key configured",
        disabled: !row.needs_key,
        "aria-label": `Key for ${row.display_name ?? row.id}`
      });
      const confirm2 = h("div");
      const save = async () => {
        status.textContent = "Saving host\u2026";
        try {
          await this.api.post("/api/hosts", { host: {
            id: row.id,
            display_name: name.value.trim(),
            protocol: protocol.value,
            base_url: base.value.trim(),
            auth_ref: authRef.value.trim(),
            enabled: enabled.checked,
            timeout: Number(timeout.value || 120),
            concurrency_limit: Number(concurrency.value || 1),
            rate_limit: Number(rate.value || 0)
          } });
          status.textContent = "Saved.";
          await reload();
        } catch (e) {
          status.textContent = e.message;
          status.className = cls("note inline err");
        }
      };
      const setKey = async (overwrite = false) => {
        try {
          const out = await this.api.post("/api/hosts/key", { host_id: row.id, key: key.value, overwrite });
          key.value = "";
          status.textContent = out.saved ? "Key saved." : "Key status updated.";
          clear(confirm2);
        } catch (e) {
          const body = e.body ?? {};
          if (body.confirm) {
            clear(confirm2, h("div", { class: "confirm" }, String(body.confirm), h(
              "div",
              { class: "row2" },
              h("button", { class: "ghost", onclick: () => clear(confirm2) }, "Cancel"),
              h("button", { class: "primary", onclick: () => void setKey(true) }, "Replace key")
            )));
          } else status.textContent = e.message;
        }
      };
      const discover = async () => {
        status.textContent = "Discovering models\u2026";
        try {
          const out = await this.api.get(`/api/models?provider=${encodeURIComponent(String(row.id))}`);
          const models = out.models ?? [];
          clear(discovered, models.length ? models.slice(0, 40).map((entry) => h("button", { class: "ghost", onclick: () => {
            model.value = String(entry.id);
          } }, String(entry.id))) : h("span", { class: "note inline" }, out.error ?? "No models returned."));
          status.textContent = models.length ? `${models.length} models discovered.` : "No models returned.";
        } catch (e) {
          status.textContent = e.message;
          status.className = cls("note inline err");
        }
      };
      const test = async () => {
        status.textContent = "Testing host\u2026";
        try {
          const out = await this.api.post("/api/hosts/test", { host_id: row.id, model: model.value.trim() });
          const check = out.check ?? {};
          const category = String(check.failure_category ?? "");
          status.textContent = check.ok ? "Connection and model listing work." : category === "local_environment" ? "Local network policy blocked the Core \u2014 this is not a model result." : String(check.error ?? "Host test failed.");
          status.className = cls(`note inline ${check.ok ? "ok" : "err"}`);
          await reload();
        } catch (e) {
          status.textContent = e.message;
          status.className = cls("note inline err");
        }
      };
      const probe = async (checkpointId = "") => {
        const targetRole = probeRoleSelect.value || "lead";
        if (!model.value.trim()) {
          status.textContent = "Enter or discover a model id first.";
          return;
        }
        status.textContent = "Preparing a one-call tool probe\u2026";
        try {
          const out = await this.api.post("/api/qualification/run", {
            host_id: row.id,
            model: model.value.trim(),
            role: targetRole,
            level: "L1",
            checkpoint_id: checkpointId
          });
          const run = out.run ?? {};
          status.textContent = run.outcome === "pass" ? `L1 tool-call probe passed for ${targetRole} (Screened).` : `L1 probe: ${run.detail ?? run.outcome ?? "did not pass"}`;
          status.className = cls(`note inline ${run.outcome === "pass" ? "ok" : "err"}`);
          clear(confirm2);
          await reload();
        } catch (e) {
          const body = e.body ?? {};
          const checkpoint = body.checkpoint_record;
          if (checkpoint?.id) {
            status.textContent = "Approve this small paid account probe to run it.";
            clear(confirm2, h(
              "div",
              { class: "confirm" },
              "This L1 probe makes one real tool-call request to this host.",
              h(
                "div",
                { class: "row2" },
                h("button", { class: "ghost", onclick: () => clear(confirm2) }, "Cancel"),
                h("button", { class: "primary", onclick: async () => {
                  await this.api.post("/api/checkpoints/resolve", { id: checkpoint.id, choice: "approve" });
                  await probe(checkpoint.id);
                } }, "Approve probe")
              )
            ));
          } else {
            status.textContent = e.message;
            status.className = cls("note inline err");
          }
        }
      };
      const chooseLead = async (checkpointId = "", override = "") => {
        if (!model.value.trim()) {
          status.textContent = "Enter or discover a model id first.";
          return;
        }
        try {
          await this.api.post("/api/lead", {
            route: { host_id: row.id, model: model.value.trim() },
            ...checkpointId ? { checkpoint_id: checkpointId } : {},
            ...override ? { override } : {}
          });
          status.textContent = `${model.value} is the selected lead route.`;
          clear(confirm2);
          await this.refresh();
        } catch (e) {
          const body = e.body ?? {};
          const checkpoint = body.checkpoint_record;
          if (checkpoint?.id) {
            clear(confirm2, h(
              "div",
              { class: "confirm" },
              e.message,
              h("p", { class: "note" }, "This route remains experimental. Approving records your route choice; it does not mark the model verified."),
              h(
                "div",
                { class: "row2" },
                h("button", { class: "ghost", onclick: () => clear(confirm2) }, "Cancel"),
                h("button", { class: "primary", onclick: async () => {
                  await this.api.post("/api/checkpoints/resolve", { id: checkpoint.id, choice: "approve" });
                  await chooseLead(checkpoint.id);
                } }, "Use experimental lead")
              )
            ));
          } else if (body.needs_override) {
            const reason = h("input", { type: "text", value: "chosen by the person for this host", "aria-label": "Why use this unqualified lead" });
            clear(confirm2, h(
              "div",
              { class: "confirm" },
              e.message,
              h("p", { class: "note" }, "This records an explicit experimental-route choice; it does not mark the model verified."),
              reason,
              h(
                "div",
                { class: "row2" },
                h("button", { class: "ghost", onclick: () => clear(confirm2) }, "Cancel"),
                h("button", { class: "primary", onclick: () => void chooseLead("", reason.value.trim() || "chosen by the person") }, "Use experimental lead")
              )
            ));
          } else status.textContent = e.message;
        }
      };
      const remove = async () => {
        try {
          await this.api.post("/api/hosts/remove", { host_id: row.id });
          await reload();
        } catch (e) {
          status.textContent = e.message;
        }
      };
      const serviceSlot = h(
        "select",
        { "aria-label": `Service slot on ${row.display_name ?? row.id}` },
        h("option", { value: "ocr" }, "OCR"),
        h("option", { value: "embeddings" }, "Embeddings")
      );
      const chooseService = async () => {
        if (!model.value.trim()) {
          status.textContent = "Enter or discover a model id first.";
          return;
        }
        try {
          await this.api.post("/api/services", {
            slot: serviceSlot.value,
            host_id: row.id,
            model: model.value.trim()
          });
          await this.refresh();
          this.render();
        } catch (e) {
          status.textContent = e.message;
        }
      };
      return h(
        "div",
        { class: "host-card" },
        h(
          "div",
          { class: "row2 tight" },
          h("span", { class: `dot ${row.enabled ? "" : "off"}` }),
          title,
          h("code", {}, String(row.id)),
          row.seeded ? h("span", { class: "dim" }, "preset") : null,
          health
        ),
        h(
          "div",
          { class: "host-grid" },
          h("label", { class: "f" }, "Display name", name),
          h("label", { class: "f" }, "Protocol", protocol),
          h("label", { class: "f" }, "Base URL", base),
          h("label", { class: "f" }, "Credential reference", authRef),
          h("label", { class: "f" }, "Timeout (s)", timeout),
          h("label", { class: "f" }, "Concurrent calls", concurrency),
          h("label", { class: "f" }, "Calls/minute (0 = no local cap)", rate)
        ),
        h("label", { class: "opt" }, enabled, h("span", {}, "Enable this host")),
        h(
          "div",
          { class: "row2" },
          h("button", { class: "ghost", onclick: () => void save() }, "Save host"),
          !row.seeded ? h("button", { class: "ghost", onclick: () => void remove() }, "Remove") : null,
          status
        ),
        row.needs_key ? h("div", { class: "row2" }, key, h("button", { class: "ghost", onclick: () => void setKey() }, "Save key")) : null,
        confirm2,
        h(
          "div",
          { class: "row2" },
          model,
          h("button", { class: "ghost", onclick: () => void discover() }, "Discover models"),
          h("button", { class: "ghost", onclick: () => void test() }, "Test"),
          probeRoleSelect,
          probeBtn,
          h("button", { class: "primary", onclick: () => void chooseLead() }, "Use as lead")
        ),
        discovered,
        row.protocol === "openai" ? h(
          "div",
          { class: "row2" },
          serviceSlot,
          h("button", { class: "ghost", onclick: () => void chooseService() }, "Use for service"),
          h("span", { class: "note inline" }, "OCR and embeddings use this exact host. Native speech remains DeepInfra-only; selection is not qualification.")
        ) : null
      );
    }
    newHostCard(reload) {
      const id = h("input", { type: "text", placeholder: "e.g. studio-lan", "aria-label": "New host id" });
      const label = h("input", { type: "text", placeholder: "Display name", "aria-label": "New host display name" });
      const base = h("input", { type: "text", placeholder: "http://127.0.0.1:1234/v1", "aria-label": "New host base URL" });
      const auth = h("input", { type: "text", placeholder: "Optional env/key reference", "aria-label": "New host credential reference" });
      const status = h("span", { class: "note inline", role: "status" });
      const add = async () => {
        try {
          await this.api.post("/api/hosts", { host: {
            id: id.value.trim(),
            display_name: label.value.trim(),
            protocol: "openai",
            base_url: base.value.trim(),
            auth_ref: auth.value.trim(),
            enabled: true,
            timeout: 120,
            concurrency_limit: 1,
            rate_limit: 0
          } });
          await reload();
        } catch (e) {
          status.textContent = e.message;
          status.className = cls("note inline err");
        }
      };
      return h(
        "div",
        { class: "host-card new-host" },
        h("strong", {}, "Add OpenAI-compatible host"),
        h(
          "div",
          { class: "host-grid" },
          h("label", { class: "f" }, "Id", id),
          h("label", { class: "f" }, "Name", label),
          h("label", { class: "f" }, "Base URL", base),
          h("label", { class: "f" }, "Credential reference", auth)
        ),
        h("div", { class: "row2" }, h("button", { class: "primary", onclick: () => void add() }, "Add host"), status)
      );
    }
    /** A stable release can ship two L3-qualified candidates, but an account
     * tool probe and its spend decision still belong to the person. */
    releaseLeadSetup() {
      const root = h("section", { class: "release-leads" });
      void this.api.get("/api/release-leads").then((data) => {
        const choices = data.choices ?? [];
        if (!choices.length) {
          clear(root);
          return;
        }
        clear(
          root,
          h("label", { class: "f" }, "First-run verified leads"),
          choices.map((choice) => {
            const key = h("input", {
              type: "password",
              autocomplete: "off",
              placeholder: choice.key?.saved ? "Key already available" : "Provider key",
              disabled: !choice.available || !!choice.key?.saved,
              "aria-label": `Key for ${choice.model}`
            });
            const status = h("span", { class: "note inline", role: "status" });
            let keySaved = !!choice.key?.saved;
            const pick = async (checkpointId = "") => {
              try {
                const out = await this.api.post("/api/release-leads/select", {
                  id: choice.id,
                  key: keySaved ? "" : key.value,
                  checkpoint_id: checkpointId
                });
                keySaved = true;
                status.textContent = out.selected ? `${choice.model} is ready as lead.` : String(out.reason ?? "Probe did not pass.");
                if (out.selected) await this.refresh();
              } catch (e) {
                const body = e.body ?? {};
                const checkpoint = body.checkpoint_record;
                if (checkpoint?.id) {
                  status.textContent = "Approve the small account probe to continue.";
                  clear(actions, h("button", { class: "primary", onclick: async () => {
                    await this.api.post("/api/checkpoints/resolve", { id: checkpoint.id, choice: "approve" });
                    await pick(checkpoint.id);
                  } }, "Approve account probe"));
                } else status.textContent = e.message;
              }
            };
            const actions = h("div", { class: "row2" });
            const label = choice.available ? "Connect and probe" : "Awaiting release qualification";
            clear(actions, choice.available ? h("button", { class: "primary", onclick: () => void pick() }, label) : null);
            return h(
              "div",
              { class: "host-card release-lead" },
              h("strong", {}, `${choice.provider} \xB7 ${choice.model}`),
              h("p", { class: "note" }, choice.available ? choice.reason ?? "" : `Unavailable: ${choice.reason ?? choice.qualification}`),
              choice.available && !keySaved ? key : null,
              actions,
              status
            );
          })
        );
      }).catch((e) => clear(root, h("p", { class: "error" }, e.message)));
      return root;
    }
    // -- page 2 --------------------------------------------------------------
    context() {
      const s = this.state();
      const text = h("textarea", { class: "f", id: this.fieldId("lib-sys"), placeholder: "What will you be working on?" });
      text.value = s.working_context ?? "";
      let length = s.reply_length ?? "long";
      const custom = h("input", {
        type: "text",
        placeholder: "custom",
        "aria-label": "Custom reply length",
        value: ["long", "short"].includes(length) ? "" : length
      });
      const seg = h("div", { class: "seg", role: "group", "aria-label": "In-chat responses" });
      let customMode = !["long", "short"].includes(length);
      custom.hidden = !customMode;
      const paint = () => clear(seg, ["long", "short", "custom"].map((v) => h("button", {
        "aria-pressed": String(customMode ? v === "custom" : length === v),
        onclick: () => {
          this.dirty = true;
          customMode = v === "custom";
          custom.hidden = !customMode;
          length = v;
          paint();
          if (customMode) custom.focus();
        }
      }, v[0].toUpperCase() + v.slice(1))));
      paint();
      let stance = s.stance ?? "answer";
      const stanceSeg = h("div", { class: "seg", role: "group", "aria-label": "Stance" });
      const paintStance = () => clear(stanceSeg, ["answer", "coach"].map((v) => h("button", {
        "aria-pressed": String(stance === v),
        onclick: () => {
          this.dirty = true;
          stance = v;
          paintStance();
        }
      }, v[0].toUpperCase() + v.slice(1))));
      paintStance();
      const status = h("span", { class: "note inline", role: "status" });
      const thread = s.session;
      const active = h(
        "details",
        {},
        h("summary", {}, "View active context"),
        h("p", {}, "Library chat instructions: " + (s.working_context || "none saved")),
        h("p", {}, "Active session: " + (thread?.session || "none"))
      );
      if (thread?.session) active.addEventListener("toggle", async () => {
        if (!active.open || active.childElementCount > 3) return;
        const lenses = h("p", {}, "Reading session lenses\u2026");
        active.append(lenses);
        try {
          const view = await this.api.tool("session_status", {}, thread.session);
          if (view.error) throw Error(String(view.detail ?? view.error));
          lenses.textContent = "Lenses adopted in this session: " + ((view.lenses ?? []).join(", ") || "none");
        } catch (err) {
          lenses.textContent = "Could not read session lenses: " + err.message;
        }
      });
      return h(
        "div",
        {},
        h("label", { class: "f" }, "Send shortcut on this device", h(
          "select",
          { onchange: (e) => remember("send", e.target.value) },
          h("option", { value: "enter", selected: preference("send") !== "modified" }, "Enter"),
          h("option", { value: "modified", selected: preference("send") === "modified" }, "Ctrl / Cmd + Enter")
        )),
        h("label", { class: "f", for: this.fieldId("lib-sys") }, "Context for chat replies"),
        text,
        h("label", { class: "f" }, "In-chat responses"),
        h("div", { class: "row2 tight" }, seg, custom),
        h("label", { class: "f" }, "Stance"),
        h("div", { class: "row2 tight" }, stanceSeg),
        h(
          "p",
          { class: "note" },
          "Answer replies directly. Coach asks before telling and gives a hint before an answer - a ",
          h("code", {}, "learn"),
          " session always uses Coach, whatever this is set to."
        ),
        h("div", { class: "row2" }, h("button", { class: "primary", onclick: async () => {
          try {
            if (customMode && !custom.value.trim()) {
              status.textContent = "Enter a custom reply length.";
              custom.focus();
              return;
            }
            const submitted = { working_context: text.value, reply_length: customMode ? custom.value.trim() : length, stance };
            await this.api.post("/api/context", submitted);
            await this.refresh();
            if (submitted.working_context !== text.value || submitted.reply_length !== (customMode ? custom.value.trim() : length) || submitted.stance !== stance) {
              status.textContent = "Previous changes saved. New edits are still unsaved.";
              return;
            }
            this.drafts.delete("context");
            if (this.page === "context" && text.isConnected) this.dirty = false;
            active.querySelector("p").textContent = "Library chat instructions: " + (submitted.working_context || "none saved");
            status.textContent = "Saved.";
          } catch (e) {
            status.textContent = e.message;
          }
        } }, "Save"), status),
        active,
        h("p", { class: "note" }, "This shapes chat replies only. Notes, concepts and offerings are written by the tier 2 model without it, so how you like replies never changes how the catalogue is written.")
      );
    }
    // -- page 3 --------------------------------------------------------------
    // A skills registry: curated servers toggle on in one step (install +
    // accept), plus a hand-add form for anything else, status per server, and
    // per-tool Allow/Ask/Deny. Outside tools stay outside the rules - their
    // results are marked untrusted, and none can write to the vault - so this
    // page only ever asks "which server, which tool", never "trust it fully".
    mcp() {
      const host = h("div", {}, h("p", { class: "dim" }, "Loading\u2026"));
      const load = () => this.api.get("/api/mcp").then((data) => clear(host, this.mcpBody(data, load))).catch((e) => clear(host, h("p", { class: "error" }, e.message)));
      load();
      return host;
    }
    mcpBody(data, reload) {
      const servers = data.servers ?? {};
      const toolSettings = data.tool_settings ?? {};
      const status = h("span", { class: "note inline", role: "status" });
      const busy = (label) => {
        status.textContent = label;
        status.className = cls("note inline");
      };
      const fail = (e) => {
        status.textContent = e.message;
        status.className = cls("note inline err");
      };
      const curatedCard = (skill) => {
        const installed = servers[skill.id];
        const on = !!installed?.enabled && installed?.library_enabled !== false;
        const toggle = h("button", { class: on ? "ghost" : "primary", onclick: async () => {
          busy(on ? "Disabling in this library\u2026" : installed ? "Enabling in this library\u2026" : "Installing and enabling\u2026");
          try {
            if (installed) {
              if (!on && !installed.enabled) await this.api.post("/api/mcp/enable", { name: skill.id, enabled: true });
              await this.api.post("/api/mcp/library", { name: skill.id, enabled: !on });
            } else {
              await this.api.post("/api/mcp/server", {
                name: skill.id,
                server: { command: skill.command, args: skill.args, env: skill.env ?? {}, enabled: true }
              });
            }
            status.textContent = "";
            reload();
          } catch (e) {
            fail(e);
          }
        } }, on ? "Disable here" : installed ? "Enable here" : "Install");
        return h(
          "div",
          { class: "srv" },
          h("span", { class: `dot ${on ? "" : "off"}` }),
          h("span", {}, h("strong", {}, skill.name), h("span", { class: "dim" }, ` \xB7 ${skill.description}`)),
          toggle
        );
      };
      const nameInput = h("input", { type: "text", placeholder: "server name" });
      const cmdInput = h("input", { type: "text", placeholder: "command, e.g. npx" });
      const argsInput = h("input", { type: "text", placeholder: "args, space-separated" });
      const envInput = h("input", { type: "text", placeholder: "env as KEY=value, comma-separated (optional)" });
      const searchInput = h("input", {
        type: "search",
        placeholder: "search the MCP registry, e.g. calendar"
      });
      const browseResults = h("div", { class: "browse-results" });
      const fillHandAdd = (name, server) => {
        nameInput.value = name;
        cmdInput.value = server.command;
        argsInput.value = server.args.join(" ");
        envInput.value = Object.entries(server.env).map(([k, v]) => `${k}=${v}`).join(", ");
        nameInput.scrollIntoView({ block: "center" });
        nameInput.focus();
      };
      const runSearch = async () => {
        clear(browseResults, h("p", { class: "dim" }, "Searching\u2026"));
        let out;
        try {
          out = await this.api.get(`/api/mcp/registry?q=${encodeURIComponent(searchInput.value.trim())}`);
        } catch (e) {
          clear(browseResults, h("p", { class: "error" }, e.message));
          return;
        }
        if (out.error) {
          clear(browseResults, h("p", { class: "note err" }, out.error));
          return;
        }
        const entries = out.servers ?? [];
        if (!entries.length) {
          clear(browseResults, h("p", { class: "dim" }, "No results."));
          return;
        }
        clear(browseResults, entries.map((entry) => h(
          "div",
          { class: "srv" },
          h("span", { class: `dot ${entry.resolvable ? "" : "nokey"}` }),
          h(
            "span",
            {},
            h("strong", {}, entry.title || entry.name),
            h("span", { class: "dim" }, ` \xB7 ${entry.description}`),
            entry.repository ? h("a", { href: entry.repository, target: "_blank", rel: "noreferrer noopener" }, " repo \u2197") : null,
            !entry.resolvable ? h("div", { class: "note" }, entry.reason) : null
          ),
          entry.resolvable ? h(
            "button",
            {
              class: "ghost",
              onclick: () => fillHandAdd(String(entry.name).split("/").pop() || entry.name, entry.server)
            },
            "Fill in below"
          ) : null
        )));
      };
      searchInput.onkeydown = (e) => {
        if (e.key === "Enter") runSearch();
      };
      const addServer = async () => {
        const name = nameInput.value.trim();
        if (!name || !cmdInput.value.trim()) {
          fail(new Error("name and command are required"));
          return;
        }
        const env = {};
        for (const pair of envInput.value.split(",").map((s) => s.trim()).filter(Boolean)) {
          const [key, ...rest] = pair.split("=");
          if (key) env[key.trim()] = rest.join("=").trim();
        }
        busy("Adding and accepting\u2026");
        try {
          await this.api.post("/api/mcp/server", { name, server: {
            command: cmdInput.value.trim(),
            args: argsInput.value.split(/\s+/).filter(Boolean),
            env,
            enabled: true
          } });
          nameInput.value = cmdInput.value = argsInput.value = envInput.value = "";
          status.textContent = "";
          reload();
        } catch (e) {
          fail(e);
        }
      };
      const toolRow = (tool) => {
        let setting = toolSettings[tool] ?? "ask";
        const seg = h("div", { class: "seg", role: "group", "aria-label": `${tool} permission` });
        const paint = () => clear(seg, ["allow", "ask", "deny"].map((v) => h("button", {
          "aria-pressed": String(setting === v),
          onclick: async () => {
            try {
              await this.api.post("/api/tool-setting", { tool, setting: v });
              setting = v;
              toolSettings[tool] = v;
              paint();
            } catch (e) {
              fail(e);
            }
          }
        }, v[0].toUpperCase() + v.slice(1))));
        paint();
        return h("div", { class: "row2 tight" }, h("span", { class: "dim" }, tool.replace(/^mcp__/, "")), seg);
      };
      const ownedRow = (name, s) => {
        const svc = s.service ?? {};
        const state = svc.plugin_state || (s.connected ? "running" : svc.state || "not running");
        const why = state === "incompatible" ? svc.contract_reason || svc.error : s.connected ? "" : svc.state === "starting" ? "Starting; its tools appear when it is ready." : svc.state === "failed" ? svc.error || "It could not start; see .librarian/logs/geographer.log." : svc.configured === false ? "Choose an installed Geo-Grapher runtime to enable it for this library." : "Not running. Start it here, or open the Geo-Grapher button at the top.";
        const canStart = !s.connected && svc.configured !== false && svc.state !== "starting";
        const runtimePreview = h("div", { role: "status" });
        const previewRuntime = async () => {
          clear(runtimePreview, "Choose the installed Geo-Grapher folder in the system dialog.");
          try {
            const plan = await this.api.post("/api/geographer/runtime/preview");
            if (plan.cancelled || plan.unavailable) {
              clear(runtimePreview, plan.cancelled ? "" : plan.unavailable);
              return;
            }
            clear(
              runtimePreview,
              h("p", {}, `Geo-Grapher ${plan.wheel_version} \xB7 ${plan.command[0]}`),
              !plan.handshake.ok ? h("p", { class: "warn" }, plan.handshake.reason) : h("button", { class: "primary", onclick: async () => {
                try {
                  await this.api.post("/api/geographer/runtime/apply", { fingerprint: plan.fingerprint });
                  reload();
                } catch (e) {
                  fail(e);
                }
              } }, "Use this runtime")
            );
          } catch (e) {
            fail(e);
          }
        };
        return h(
          "div",
          { class: "srv-block" },
          h(
            "div",
            { class: "srv" },
            h("span", { class: `dot ${s.connected ? "" : svc.state === "failed" ? "off" : "nokey"}` }),
            h(
              "span",
              {},
              h("strong", {}, name),
              h("span", { class: "dim" }, ` \xB7 this library's own service \xB7 ${state} \xB7 ${s.tools ?? 0} tool${s.tools === 1 ? "" : "s"}`)
            ),
            canStart ? h("button", { class: "primary", onclick: async () => {
              busy("Starting Geo-Grapher\u2026");
              try {
                await this.api.post("/api/geographer/start");
                status.textContent = "";
                setTimeout(reload, 1500);
              } catch (e) {
                fail(e);
              }
            } }, "Start") : null,
            s.connected || svc.state === "starting" ? h("button", { onclick: async () => {
              try {
                await this.api.post("/api/geographer/stop");
                reload();
              } catch (e) {
                fail(e);
              }
            } }, "Stop Geo-Grapher") : h("button", { onclick: previewRuntime }, "Choose Geo-Grapher runtime")
          ),
          runtimePreview,
          why ? h("p", { class: svc.state === "failed" ? "note err" : "note" }, why) : null,
          s.shadows_mcp_json ? h("p", { class: "note" }, 'An older hand-added "' + name + `" entry in your MCP file is ignored: this library's service replaces it.`) : null,
          (s.tool_names ?? []).length ? h("details", { class: "tool-perms" }, h("summary", {}, `Permissions for ${name} (${s.tool_names.length} tools)`), s.tool_names.map(toolRow)) : null
        );
      };
      const serverRows = Object.entries(servers).map(([name, s]) => s.library_owned ? ownedRow(name, s) : h(
        "div",
        { class: "srv-block" },
        h(
          "div",
          { class: "srv" },
          h("span", { class: `dot ${s.connected ? "" : s.error ? "off" : "nokey"}` }),
          h(
            "span",
            {},
            h("strong", {}, name),
            h("span", { class: "dim" }, ` \xB7 ${s.command}${(s.args ?? []).length ? " " + s.args.join(" ") : ""}`),
            (s.env ?? []).length ? h("span", { class: "dim" }, ` \xB7 env: ${s.env.join(", ")}`) : null,
            h("span", { class: "dim" }, ` \xB7 ${s.tools ?? 0} tool${s.tools === 1 ? "" : "s"}`)
          ),
          s.library_enabled === void 0 ? null : h("button", {
            class: s.library_enabled ? "ghost" : "primary",
            title: "Whether this library uses it; every library decides for itself",
            onclick: async () => {
              busy(s.library_enabled ? "Disabling in this library\u2026" : "Enabling in this library\u2026");
              try {
                await this.api.post("/api/mcp/library", { name, enabled: !s.library_enabled });
                status.textContent = "";
                reload();
              } catch (e) {
                fail(e);
              }
            }
          }, s.library_enabled ? "Disable here" : "Enable here"),
          h("button", { class: "ghost", title: "Installed for you: pausing stops it in every library", onclick: async () => {
            busy(s.enabled ? "Pausing everywhere\u2026" : "Resuming\u2026");
            try {
              await this.api.post("/api/mcp/enable", { name, enabled: !s.enabled });
              status.textContent = "";
              reload();
            } catch (e) {
              fail(e);
            }
          } }, s.enabled ? "Pause all" : "Resume all"),
          h("button", { class: "ghost", onclick: async () => {
            busy("Removing\u2026");
            try {
              await this.api.post("/api/mcp/remove", { name });
              status.textContent = "";
              reload();
            } catch (e) {
              fail(e);
            }
          } }, "Remove")
        ),
        s.error ? h("p", { class: "note err" }, s.error) : null,
        s.unpinned ? h("p", { class: "note err" }, `Not pinned: ${s.unpinned}`) : null,
        s.changed_since_enabled ? h("p", { class: "note" }, "Its definition changed after this library turned it on - still on here; worth a look.") : null,
        (s.tool_names ?? []).length ? h("details", { class: "tool-perms" }, h("summary", {}, `Permissions for ${name} (${s.tool_names.length} tools)`), s.tool_names.map(toolRow)) : null
      ));
      return h(
        "div",
        {},
        h("h3", {}, "Sandbox output"),
        h("p", {}, "Keep files a sandbox or Workbench run writes. Disk usage is uncapped during execution; files are checked afterwards. Permission to run a script is separate. Ask applies in Auto mode too."),
        toolRow("sandbox_output"),
        h("label", { class: "f" }, "Skills registry"),
        h("p", { class: "note" }, "Installed once for you, then enabled per library, off until you turn it on: a history library and a software library each choose their own tools."),
        CURATED_SKILLS.map(curatedCard),
        h("label", { class: "f" }, "Browse the MCP Registry"),
        h(
          "div",
          { class: "row2 tight" },
          searchInput,
          h("button", { class: "ghost", onclick: runSearch }, "Search")
        ),
        browseResults,
        h("label", { class: "f" }, "Add a server by hand"),
        h("div", { class: "row2 tight" }, nameInput, cmdInput),
        h("div", { class: "row2 tight" }, argsInput, envInput),
        h("div", { class: "row2" }, h("button", { class: "primary", onclick: addServer }, "Add and accept"), status),
        h("label", { class: "f" }, "Servers"),
        serverRows.length ? serverRows : h("p", { class: "dim" }, "None configured yet."),
        h(
          "p",
          { class: "note" },
          "Outside tools stay outside the rules: their results are marked untrusted, clerk tasks ",
          "never call them, and none can write to the vault. Each tool defaults to Ask until set otherwise. Meanwhile, ",
          "the librarian itself is an MCP server: ",
          h("code", {}, "resource-librarian mcp"),
          " (see the Cowork plugin)."
        )
      );
    }
    contentRoots() {
      const host = h("div", {}, h("p", { class: "dim" }, "Loading attached content roots\u2026"));
      const paint = async () => {
        try {
          const data = await this.api.get("/api/content-roots");
          const status = h("p", { role: "status" }, "");
          const rows = data.roots ?? [];
          clear(
            host,
            h("label", { class: "f" }, "Attached read-only content roots"),
            rows.length ? rows.map((row) => {
              const root = String(row.path);
              const apply = h("button", { class: "ghost", disabled: true }, "Detach this root");
              let fingerprint = "";
              const preview = h("button", { class: "ghost", onclick: async () => {
                apply.disabled = true;
                try {
                  const plan = await this.api.post("/api/content-roots/detach/preview", { root });
                  fingerprint = plan.manifest_fingerprint;
                  apply.disabled = false;
                  status.textContent = `Ready to detach ${root}. Files at the target remain in place.`;
                } catch (e) {
                  status.textContent = e.message;
                }
              } }, "Preview detach");
              apply.onclick = async () => {
                apply.disabled = true;
                try {
                  const result = await this.api.post("/api/content-roots/detach/apply", { root, fingerprint });
                  await paint();
                  const message = host.querySelector('[role="status"]');
                  if (message) message.textContent = result.index_state === "refreshed" ? "Detached. Target files and any separate project permissions remain in place." : "Detached. Index refresh is still required.";
                } catch (e) {
                  status.textContent = e.message;
                }
              };
              return h("div", { class: "srv" }, h("code", {}, root), preview, apply);
            }) : h("p", { class: "dim" }, "No attached read-only content roots."),
            status
          );
        } catch (e) {
          clear(host, h("p", { class: "error" }, e.message));
        }
      };
      void paint();
      return host;
    }
    // -- page 4 --------------------------------------------------------------
    library(health) {
      const host = h("div", {}, h("p", { class: "dim" }, "Loading\u2026"));
      this.api.get("/api/library").then((lib) => {
        const promo = h(
          "select",
          { id: this.fieldId("lib-promo") },
          [["person", "person (default): a person accepts every promotion"], ["agent", "agent: the librarian may promote, except sensitive material"]].map(([v, label]) => h("option", { value: v, selected: lib.promotion?.mode === v }, label))
        );
        const status = h("span", { class: "note inline", role: "status" });
        let confirmed = promo.value;
        promo.onchange = async () => {
          promo.disabled = true;
          try {
            await this.api.post("/api/library", { promotion_mode: promo.value });
            confirmed = promo.value;
            status.textContent = "Saved to the vault's config.";
          } catch (error) {
            try {
              confirmed = (await this.api.get("/api/library")).promotion.mode;
              status.textContent = `Change failed: ${error.message}. Current promotion policy: ${confirmed}.`;
            } catch {
              status.textContent = "Could not confirm the current policy. Showing the last confirmed value.";
            }
            promo.value = confirmed;
          } finally {
            promo.disabled = false;
          }
        };
        const keyBox = h("div", { class: "key-entry" });
        let opened = null;
        const keyEntry = (c, row) => {
          opened?.setAttribute("aria-expanded", "false");
          if (opened === row) {
            opened = null;
            clear(keyBox);
            return;
          }
          opened = row;
          row.setAttribute("aria-expanded", "true");
          const label = String(c.name).replace(/^key: /, "");
          const input = h("input", {
            type: "password",
            autocomplete: "off",
            "aria-label": `${label} key`,
            placeholder: c.ok ? `Replace the key (${c.detail})` : `Paste the ${label} key`
          });
          const said = h("span", { class: "note inline", role: "status" });
          const save = async () => {
            if (!input.value.trim()) return;
            said.textContent = "Saving\u2026";
            try {
              const out = await this.api.post("/api/keys", { provider: c.key, key: input.value.trim(), overwrite: true });
              input.value = "";
              said.textContent = out.check?.ok ? out.check.status : `Saved, but the provider said: ${out.check?.error ?? "no answer"}`;
              said.className = cls(`note inline ${out.check?.ok ? "ok" : "err"}`);
              await this.refresh();
              const line = row.closest(sel(".srv"));
              line?.querySelector(sel(".dot"))?.setAttribute("class", cls("dot"));
              const detail = line?.querySelector(sel(".key-detail"));
              if (detail) detail.textContent = " \xB7 saved in this computer's key store";
            } catch (e) {
              said.textContent = e.message;
              said.className = cls("note inline err");
            }
          };
          input.onkeydown = (e) => {
            if (e.key === "Enter") void save();
          };
          clear(keyBox, h(
            "div",
            { class: "confirm" },
            h("label", { class: "f" }, `${label} key`),
            h(
              "div",
              { class: "row2 tight" },
              input,
              h("button", { class: "primary", onclick: () => void save() }, "Save key"),
              h("button", { class: "ghost", onclick: () => keyEntry(c, row) }, "Cancel")
            ),
            said,
            h("small", { class: "dim" }, "Kept in this computer's key store, never in a library. Settings \u2192 Providers & keys lists every key.")
          ));
          input.focus();
        };
        const reviewStatus = h("span", { class: "note inline", role: "status" });
        const reviewBox = (key, label, hint) => {
          const box = h("input", { type: "checkbox", id: this.fieldId(`lib-${key}`) });
          box.checked = !!lib.clerk?.[key];
          box.onchange = async () => {
            try {
              await this.api.post("/api/library", { review: { [key]: box.checked } });
              reviewStatus.textContent = "Saved to the library's config.";
            } catch (e) {
              box.checked = !box.checked;
              reviewStatus.textContent = e.message;
            }
          };
          return h("div", { class: "srv" }, box, h("label", { for: this.fieldId(`lib-${key}`) }, h("strong", {}, label), h("span", { class: "dim" }, ` \xB7 ${hint}`)));
        };
        if (!health) {
          const access = h("div", {}, h("p", {}, "Reading current permissions\u2026"));
          void Promise.allSettled([this.api.get("/api/projects"), this.api.get("/api/mcp")]).then(([projects, mcp]) => {
            const folders = projects.status === "fulfilled" ? projects.value : null;
            const tools = mcp.status === "fulfilled" ? mcp.value : null;
            const enabled = tools ? Object.entries(tools.servers ?? {}).filter(([, s]) => s.enabled && s.library_enabled !== false) : [];
            clear(
              access,
              h("h3", {}, "What can the librarian do here?"),
              h("p", {}, folders ? folders.enabled ? "Project access enabled. Folders allowing edit proposals: " + ((folders.roots ?? []).filter((r) => r.writes).map((r) => r.path).join(", ") || "none") + ". Each change requires approval." : "Project access is off." : "Project access could not be verified."),
              h("button", { class: "ghost", onclick: () => this.open("projects") }, "Manage folder permissions"),
              h("p", {}, tools ? "Enabled external servers: " + (enabled.map(([name, s]) => name + (s.connected ? " (connected)" : " (disconnected)")).join(", ") || "none") + ". Each tool uses its Allow, Ask or Deny rule." : "External tool access could not be verified."),
              h("button", { class: "ghost", onclick: () => this.open("mcp") }, "Manage external tools")
            );
          });
          clear(
            host,
            access,
            this.contentRoots(),
            h("label", { class: "f", for: this.fieldId("lib-promo") }, "Promotion"),
            h("div", { class: "row2 tight" }, promo, status),
            h("label", { class: "f" }, "Review"),
            reviewBox(
              "review_replies",
              "Check replies",
              "the claims a reply makes about the notes it links are checked against those notes; the verdict shows under the reply"
            ),
            reviewBox(
              "review_offerings",
              "Check drafted offerings",
              "each claim is checked before the draft is staged; a challenged claim kept by the librarian needs you to promote it"
            ),
            reviewBox(
              "review_final_verdicts",
              "Check research conclusions",
              "an independent Oracle checks offering summaries and final replies against the original source conditions"
            ),
            h("p", { class: "note" }, "Run by the small-tasks model (tier 3), or ", h("code", {}, "route_review"), " under [clerk]. A high effort setting also turns these on for its turns. ", reviewStatus),
            h("label", { class: "f" }, "Distribution posture"),
            h("p", {}, String(lib.usage?.distribution_posture ?? "private"), h("span", { class: "dim" }, " \xB7 set in the vault's config")),
            h("label", { class: "f" }, "Clerk route"),
            h("p", {}, lib.clerk?.provider ? `configured: ${lib.clerk.provider}` : "tier 3 model, else queued")
          );
          return;
        }
        clear(
          host,
          h("label", { class: "f" }, "Capabilities on this install"),
          (lib.doctor ?? []).map((c) => h(
            "div",
            { class: "srv" },
            h("span", { class: `dot ${c.ok ? "" : c.required ? "off" : "nokey"}` }),
            h("span", {}, c.key ? h(
              "button",
              {
                class: "link",
                title: `${c.ok ? "Replace" : "Add"} this key`,
                "aria-expanded": "false",
                onclick: (e) => keyEntry(c, e.currentTarget)
              },
              h("strong", {}, c.name)
            ) : h("strong", {}, c.name), h("span", { class: "key-detail" }, ` \xB7 ${c.detail ?? ""}`))
          )),
          keyBox
        );
      }).catch((e) => clear(host, h("p", { class: "error" }, e.message)));
      return host;
    }
    /** The closed topic list (About/Topics.md) and the topics proposed for it (R8): only
     *  here does a proposal join the list - accepted as proposed, renamed, or rejected. */
    async paintTopics(host) {
      clear(host, h("p", { class: "dim" }, "Loading topics\u2026"));
      const status = h("span", { class: "note inline", role: "status" });
      const reload = () => {
        this.drafts.delete("topics");
        if (host.isConnected) this.dirty = false;
        void this.paintTopics(host);
      };
      let out;
      try {
        out = await this.api.tool("topics_list", {});
        if (out.error) throw new Error(String(out.detail ?? out.error));
      } catch (e) {
        clear(host, h("p", { class: "error" }, e.message));
        return;
      }
      const propose = h("button", { class: "ghost", onclick: async () => {
        status.textContent = "Asking the clerk to group the sources\u2026";
        try {
          const r = await this.api.tool("topic_propose", { only_unfiled: false });
          if (r.error) throw new Error(String(r.detail ?? r.error));
          status.textContent = r.detail ? String(r.detail) : `${(r.proposed ?? []).length} proposed.`;
          reload();
        } catch (e) {
          status.textContent = e.message;
        }
      } }, "Propose topics");
      const refresh = h("button", {
        class: "ghost",
        title: "Rewrite the topic indexes and the Master Index from the notes",
        onclick: async () => {
          try {
            const result = await this.api.tool("views_refresh", {});
            if (result.error || result.refused) throw new Error(String(result.detail ?? result.error ?? result.refused));
            status.textContent = "Indexes rewritten.";
          } catch (e) {
            status.textContent = e.message;
          }
        }
      }, "Rewrite indexes");
      const proposal = (p) => {
        const name = h("input", { type: "text", value: p.name, "aria-label": "Topic name" });
        const file = h("input", { type: "checkbox", checked: p.acceptance_progress?.refile ?? true });
        const accept = h("button", { class: "primary", onclick: async () => {
          try {
            const r = await this.api.tool("staging_decide", {
              item_ids: [p.id],
              decision: "accept",
              ...p.staged_revision ? { staged_revision: p.staged_revision } : {},
              fields: { name: name.value, refile: file.checked }
            });
            const one = (r.results ?? [])[0] ?? r;
            if (r.error || one.error || one.refused) throw new Error(String(one.detail ?? one.error ?? r.detail ?? r.error));
            status.textContent = `${one.topic} accepted; ${(one.refiled ?? []).filter((x) => x.topic && !x.unchanged).length} source(s) filed under it.`;
            reload();
          } catch (e) {
            status.textContent = e.message;
          }
        } }, p.acceptance_progress ? "Finish acceptance" : "Accept");
        return h(
          "div",
          { class: "srv" },
          name,
          h("label", { class: "note inline" }, file, ` file its ${p.sources} source${p.sources === 1 ? "" : "s"} under it`),
          p.duplicate_of ? h("span", { class: "warn" }, `close to ${p.duplicate_of}`) : null,
          p.acceptance_progress ? h(
            "span",
            { class: "warn" },
            `Partly applied; review before finishing. Completed: ${(p.acceptance_progress.completed_paths ?? []).join(", ")}`
          ) : null,
          accept
        );
      };
      clear(
        host,
        h("p", {}, (out.topics ?? []).map((t) => `${t.topic} (${t.sources})`).join(" \xB7 ")),
        out.unfiled ? h("p", { class: "note" }, `${out.unfiled} source${out.unfiled === 1 ? "" : "s"} Unfiled.`) : null,
        (out.not_accepted ?? []).length ? h("p", { class: "warn" }, `Filed under topics not in the list: ${out.not_accepted.join(", ")}.`) : null,
        (out.proposed ?? []).length ? h("p", { class: "note" }, "Proposed from the library's own sources (details in Staging \u2192 Topics):") : null,
        (out.proposed ?? []).map(proposal),
        h(
          "div",
          { class: "row2 tight" },
          propose,
          refresh,
          h("button", { class: "ghost", onclick: reload }, "Reload topics (discards edits)"),
          status
        )
      );
    }
    /** The domain profile this library was created with (profiles.py): what it
     *  suggests and where each item stands. Suggestions only - each is taken up
     *  through its own gate (a pack's Accept below, a server's Enable here on
     *  the MCP servers page). */
    async paintProfile(host) {
      try {
        const out = await this.api.tool("library_profile", {});
        if (!out.profile) {
          clear(host);
          return;
        }
        const done = (state) => state === "accepted" || state === "enabled here" || state === "available";
        const item = (kind, name, state) => h(
          "div",
          { class: "srv" },
          h("span", { class: `dot ${done(state) ? "" : "nokey"}` }),
          h("span", {}, h("strong", {}, name), h("span", { class: "dim" }, ` \xB7 ${kind} \xB7 ${state}`))
        );
        clear(
          host,
          h("label", { class: "f" }, `Set up for its domain: the ${out.profile} profile`),
          (out.content_model_added ?? []).length ? h("p", { class: "note" }, `Added at creation: ${out.content_model_added.join("; ")}.`) : null,
          (out.lens_packs ?? []).map((p) => item("lens pack - accept it below", p.name, p.state)),
          (out.mcp_servers ?? []).map((m) => item("outside server - MCP servers page", m.name, m.state)),
          (out.workflows ?? []).map((w) => item("workflow", w.name, w.state)),
          h("p", { class: "note" }, "Suggestions only: nothing here is accepted, installed or turned on until you do it.")
        );
      } catch {
        clear(host);
      }
    }
    /** Lens packs (lens_packs.py): a plugin's or domain pack's hand-written
     *  lenses. Nothing is installed until a person accepts a pack's exact text;
     *  a pack whose file changed since shows as changed and needs accepting again. */
    async paintPacks(host, message = "") {
      try {
        const out = await this.api.tool("lens_packs", {});
        if (out.error) throw new Error(String(out.detail ?? out.error));
        const packs = out.packs ?? [];
        const status = h("span", { class: "note inline", role: "status" }, message);
        clear(
          host,
          h("p", { class: "note" }, "A pack's lenses are instructions someone else wrote for the model. Read them before accepting; nothing is used until a person adopts a lens in a thread."),
          packs.length ? packs.map((p) => h(
            "div",
            { class: "srv" },
            h("span", { class: `dot ${p.state === "accepted" ? "" : p.state === "invalid" ? "off" : "nokey"}` }),
            h(
              "span",
              {},
              h("strong", {}, p.name),
              ` \xB7 ${p.origin} \xB7 ${p.state} \xB7 ${p.lenses.length} lens${p.lenses.length === 1 ? "" : "es"}`,
              p.description ? h("small", { class: "dim" }, ` \u2014 ${p.description}`) : null,
              h("details", {}, h("summary", {}, "Lenses"), h("ul", {}, p.lenses.map((n) => h("li", {}, n)))),
              p.problems.length ? h("p", { class: "note err" }, p.problems.slice(0, 5).join("; ")) : null
            ),
            p.state === "not accepted" || p.state === "changed" ? h("button", { class: "ghost", onclick: async () => {
              try {
                const r = await this.api.tool("lens_pack_accept", { name: p.name });
                if (r.error) throw new Error(String(r.detail ?? r.error));
                void this.paintPacks(host, `${p.name}: ${r.lenses.length} lens(es) installed${r.replaced ? `, ${r.replaced} replaced` : ""}.`);
              } catch (e) {
                status.textContent = e.message;
              }
            } }, p.state === "changed" ? "Accept the new version" : "Accept") : null
          )) : h("p", { class: "dim" }, "No lens packs. A plugin or domain pack adds one to .librarian/lens_packs/."),
          status
        );
      } catch (e) {
        clear(host, h("p", { class: "error" }, e.message));
      }
    }
    /** Workflows this library saved (save_workflow, draft_workflow_from_trace). One an agent
     *  saved runs unattended only after a person reads its exact text and accepts it
     *  (accept_workflow is person-only); an edit revokes that. F-R3-21: no
     *  control offered the accept, so a drafted template could never be reused. */
    async paintWorkflows(host, message = "") {
      try {
        const out = await this.api.tool("list_workflows", {});
        if (out.error) throw new Error(String(out.detail ?? out.error));
        const own2 = (out.definitions ?? []).filter((d) => d.origin !== "standard");
        const status = h("span", { class: "note inline", role: "status" }, message);
        const text = (d) => {
          const pre = h("pre", { class: "yaml" }, "Loading\u2026");
          void this.api.tool("show_workflow", { name: d.name }).then((r) => {
            pre.textContent = r.error ? String(r.detail ?? r.error) : String(r.yaml ?? "");
          }).catch((e) => {
            pre.textContent = e.message;
          });
          return pre;
        };
        clear(
          host,
          h("p", { class: "note" }, "A workflow an agent saved runs without anyone watching each step once accepted. Read its text before accepting; the acceptance is tied to that exact text."),
          own2.length ? own2.map((d) => h(
            "div",
            { class: "srv" },
            h("span", { class: `dot ${d.accepted ? "" : d.valid ? "nokey" : "off"}` }),
            h(
              "span",
              {},
              h("strong", {}, d.name),
              ` \xB7 ${d.kind} \xB7 ${d.accepted ? "accepted" : d.valid ? "waiting for your acceptance" : "invalid"}`,
              d.purpose ? h("small", { class: "dim" }, ` \u2014 ${d.purpose}`) : null,
              Object.keys(d.inputs ?? {}).length ? h("small", { class: "dim" }, ` \xB7 inputs: ${Object.keys(d.inputs).join(", ")}`) : null,
              (() => {
                const details = h("details", {}, h("summary", {}, "Text"));
                details.addEventListener("toggle", () => {
                  if (details.open && details.childElementCount === 1) details.append(text(d));
                });
                return details;
              })()
            ),
            !d.accepted && d.valid ? h("button", { class: "ghost", onclick: async () => {
              try {
                const r = await this.api.tool("accept_workflow", { name: d.name });
                if (r.error) throw new Error(String(r.detail ?? r.error));
                void this.paintWorkflows(host, `${d.name}: accepted.`);
              } catch (e) {
                status.textContent = e.message;
              }
            } }, "Accept") : null
          )) : h("p", { class: "dim" }, "No saved workflows. A thread's check-out can draft one from its own reads."),
          status
        );
      } catch (e) {
        clear(host, h("p", { class: "error" }, e.message));
      }
    }
    /** Standard model catalogues (model_catalog.py): a provider's models,
     *  already profiled once and shipped with the package. Adopting one writes
     *  its Source notes straight in - each was reviewed once already, so this
     *  is reusing that review, not asking the vault to trust a fresh draft. */
    async paintModelCatalogs(host, message = "") {
      try {
        const out = await this.api.tool("model_catalog_status", {});
        if (out.error) throw new Error(String(out.detail ?? out.error));
        const catalogs = out.catalogues ?? [];
        const status = h("span", { class: "note inline", role: "status" }, message);
        clear(
          host,
          h("p", { class: "note" }, "Each model here was already profiled once from its provider's own listing page - adopting a catalogue reuses that, instead of profiling every model again in this vault."),
          catalogs.length ? catalogs.map((c) => h(
            "div",
            { class: "srv" },
            h("span", { class: `dot ${c.held === c.models ? "" : "nokey"}` }),
            h(
              "span",
              {},
              h("strong", {}, c.provider),
              ` \xB7 ${c.held}/${c.models} models held`,
              c.needs_attention?.length ? h(
                "p",
                { class: "warn" },
                `Review incomplete/unfindable Source notes: ${c.needs_attention.slice(0, 5).join(", ")}. Existing notes are not overwritten by re-adoption.`
              ) : null
            ),
            c.held < c.models ? h("button", { class: "ghost", onclick: async (e) => {
              const button = e.currentTarget;
              button.disabled = true;
              try {
                const r = await this.api.tool("model_catalog_adopt", { provider: c.provider });
                if (r.error) throw new Error(String(r.detail ?? r.error));
                await this.paintModelCatalogs(host, `${c.provider}: ${r.written} model(s) added${r.already_held ? `, ${r.already_held} already held` : ""}${r.failed.length ? `, ${r.failed.length} failed` : ""}${r.not_findable?.length ? `, ${r.not_findable.length} need findability review` : ""}.` + (r.failed.length ? ` Review before retrying: ${r.failed.slice(0, 3).map((f) => `${f.name}: ${f.error}`).join("; ")}` : ""));
              } catch (e2) {
                status.textContent = e2.message;
              } finally {
                if (button.isConnected) button.disabled = false;
              }
            } }, c.held ? "Adopt the rest" : "Adopt") : null
          )) : h("p", { class: "dim" }, "No standard model catalogues are bundled with this install."),
          status
        );
      } catch (e) {
        clear(host, h("p", { class: "error" }, e.message));
      }
    }
  };

  // src/work.ts
  var _WorkBoard = class _WorkBoard {
    constructor(api, onAdd = () => {
    }) {
      this.api = api;
      this.onAdd = onAdd;
      this.el = h("section", { class: "work-host", "aria-label": "Work tickets" });
      this.body = this.el;
      this.version = 0;
      this.detailRefresh = null;
      this.workNotice = h("span", { class: "dim", role: "status", "aria-live": "polite" });
    }
    dispose() {
      ++this.version;
    }
    workChanged() {
      this.workNotice.textContent = "Work updated. Refresh for the latest status.";
      if (this.detailRefresh) this.detailRefresh.disabled = false;
    }
    /** What was delivered, said plainly: a kept candidate is never presented as landed. */
    static workDelivery(t) {
      if (t.outcome === "landed") return "Landed";
      if (t.outcome === "candidate" && t.completion_target === "landed")
        return t.status === "completed" ? "Candidate only (not landed)" : "Candidate kept (not landed)";
      if (t.outcome === "candidate") return "Candidate ready (not landed)";
      if (t.outcome) return `Delivered: ${String(t.outcome).replace(/_/g, " ")}`;
      return t.completion_target === "landed" ? "Not landed yet" : "Nothing delivered yet";
    }
    /** The reason in plain words, with the recorded code kept beside it. */
    static workReason(t, brief = false) {
      const reason = String(t.reason || "");
      const code = reason.match(/^(WORK_[A-Z_]+)/)?.[1] ?? "";
      const plain = _WorkBoard.workBlockers[code];
      return plain ? brief ? plain : `${plain}. ${reason}` : reason;
    }
    /** The one thing to do next, from the ticket's status. */
    static workNext(t) {
      switch (t.status) {
        case "draft":
          return "Next: prepare the plan.";
        case "planning":
          return "Next: wait while the plan is prepared.";
        case "awaiting_approval":
          return "Next: read the plan, then approve it or edit the work.";
        case "queued":
        case "running":
        case "validating":
          return "Next: nothing; the work is running.";
        case "blocked":
          return t.approval ? "Next: resolve the blocker shown, then Resume (approval still stands)." : "Next: prepare the plan again; the earlier approval no longer applies.";
        case "failed":
          return "Next: the result was refused. Revise the work to try again; the evidence is kept.";
        case "completed":
          return t.outcome === "candidate" ? "Next: review the candidate commit and land it yourself if you accept it." : "Next: nothing; the work is finished.";
        case "cancelled":
          return "Next: nothing; the work was cancelled.";
        default:
          return "";
      }
    }
    async load() {
      const version = ++this.version;
      this.detailRefresh = null;
      this.workNotice.textContent = "";
      clear(this.body, h("p", { class: "pad", role: "status" }, "Loading work\u2026"));
      try {
        const rows = [];
        let after = "", integrity = "";
        do {
          const out = await this.api.tool("work_list", { after, limit: 100 });
          if (out.error) throw new Error(out.detail || out.error);
          rows.push(...out.tickets);
          after = out.next_cursor;
          integrity = out.integrity || integrity;
        } while (after && version === this.version);
        if (version !== this.version) return;
        const groups = [
          ["Planning", ["draft", "planning"]],
          ["Awaiting approval", ["awaiting_approval"]],
          ["Active", ["queued", "running", "validating"]],
          ["Needs attention", ["blocked"]],
          ["Finished", ["completed", "failed", "cancelled"]]
        ];
        const reconcileError = h("p", { class: "error", role: "alert" });
        const reconcile = async () => {
          if (!confirm("Reconcile the work records? A damaged tail is set aside (kept, not deleted). After a restored or copied library, approvals are withdrawn and each ticket needs a fresh decision.")) return;
          const out = await this.api.tool("work_reconcile", { reason: `Reconciled from the Work board: ${integrity}` });
          if (out.error) reconcileError.textContent = out.detail || out.error;
          else if (version === this.version) await this.load();
        };
        clear(this.body, h(
          "div",
          { class: "pad work-board" },
          integrity ? h(
            "div",
            { class: "work-integrity", role: "alert" },
            h(
              "p",
              {},
              h("strong", {}, "Work records need reconciliation. "),
              "Tickets can be read, but no work can change or run until this is resolved."
            ),
            h("p", { class: "dim" }, integrity),
            h("button", { onclick: () => void reconcile() }, "Reconcile work records"),
            reconcileError
          ) : null,
          h(
            "div",
            { class: "work-toolbar" },
            this.workNotice,
            h("p", { class: "dim" }, "Ask Librarian to create a ticket. Open a tile to review its plan, progress or result."),
            h("button", { class: "ghost", onclick: () => void this.load() }, "Refresh")
          ),
          !rows.length ? h("p", { class: "dim" }, "No work tickets in this library.") : null,
          h("div", { class: "work-columns" }, groups.map(([title, states]) => {
            const tickets = rows.filter((t) => states.includes(t.status));
            return h(
              "section",
              { class: "work-column", "aria-label": title },
              h(
                "div",
                { class: "work-column-head" },
                h("h3", {}, title, h("span", { class: "work-count" }, String(tickets.length))),
                h("button", {
                  class: "work-add",
                  type: "button",
                  title: "Ask Librarian to create a ticket",
                  "aria-label": "Create a work ticket",
                  onclick: () => this.onAdd()
                }, "+")
              ),
              !tickets.length ? h("p", { class: "work-empty" }, "No tickets") : null,
              tickets.map((t) => h(
                "button",
                {
                  class: "work-card",
                  "data-status": t.status,
                  onclick: () => void this.openWork(t.id)
                },
                h("strong", {}, t.objective),
                h("span", {}, `${t.type.replace(/_/g, " ")} \xB7 ${t.owner}`),
                h("small", { class: "work-status" }, String(t.status).replace(/_/g, " ")),
                h("span", { class: "dim" }, `Target: ${t.completion_target.replace(/_/g, " ")}`),
                h("span", { class: "work-label" }, _WorkBoard.workDelivery(t)),
                t.reason ? h("small", { class: "work-card-reason" }, _WorkBoard.workReason(t, true)) : null,
                h("small", { class: "dim" }, _WorkBoard.workNext(t))
              ))
            );
          }))
        ));
      } catch (error) {
        if (version === this.version) clear(this.body, h(
          "div",
          { class: "pad" },
          h("p", { class: "error", role: "alert" }, `Work could not be loaded: ${error.message}`),
          h("button", { onclick: () => void this.load() }, "Retry")
        ));
      }
    }
    async openWork(id) {
      const version = ++this.version;
      this.detailRefresh = null;
      this.workNotice.textContent = "";
      try {
        const ticket = await this.api.tool("work_get", { ticket_id: id });
        if (ticket.error) throw new Error(ticket.detail || ticket.error);
        if (version !== this.version) return;
        const errorBox = h("p", { class: "error", role: "alert" });
        const actions = h("div", { class: "work-toolbar" });
        const perform = async (name, args = {}) => {
          actions.querySelectorAll("button").forEach((b) => b.disabled = true);
          try {
            const out = await this.api.tool(name, {
              ticket_id: id,
              version: ticket.version,
              request_key: crypto.randomUUID(),
              ...args
            });
            if (out.error) throw new Error(out.detail || out.error);
            if (version === this.version) await this.load();
          } catch (error) {
            errorBox.textContent = `${error.message} Refresh this ticket before deciding again.`;
            if (this.detailRefresh) this.detailRefresh.disabled = false;
          }
        };
        if (["draft", "planning", "blocked"].includes(ticket.status) && !ticket.approval)
          actions.append(h("button", { onclick: () => void perform("work_prepare") }, "Prepare plan"));
        const approve = h("button", { disabled: true, onclick: () => void perform("work_approve", {
          proposal_sha256: ticket.proposal?.sha256
        }) }, "Approve and run");
        if (ticket.status === "awaiting_approval") actions.append(approve);
        if (ticket.status === "blocked" && ticket.approval) {
          const unsettled = (ticket.attempts ?? []).filter((a) => a.status === "reserved" || a.status === "uncertain");
          if (unsettled.length) {
            const form = h(
              "section",
              {},
              h("h3", {}, "Reconcile interrupted attempts"),
              h("p", {}, "Enter a receipt reference or describe how you verified delivery and cost before resuming.")
            );
            const rows = unsettled.map((attempt) => {
              const cost = h("input", { type: "number", min: "0", step: "any" });
              const disposition = h(
                "select",
                { onchange: () => {
                  if (disposition.value === "not_sent") {
                    cost.value = "0";
                    cost.disabled = true;
                  } else {
                    cost.disabled = false;
                  }
                } },
                h("option", { value: "" }, "Select disposition"),
                h("option", { value: "not_sent" }, "Confirmed never sent"),
                h("option", { value: "settled" }, "Provider cost confirmed")
              );
              const evidence = h("textarea", { maxlength: 4e3 });
              form.append(h(
                "fieldset",
                {},
                h("legend", {}, `${attempt.id} \xB7 ${attempt.status} \xB7 $ ${attempt.reservation_usd} reserved`),
                h("label", {}, "Disposition ", disposition),
                h("label", {}, "Settled cost (USD) ", cost),
                h("label", {}, "Evidence ", evidence)
              ));
              return { attempt, disposition, cost, evidence };
            });
            const reconcile = h("button", { onclick: async () => {
              if (rows.some((r) => !r.disposition.value || !r.evidence.value.trim() || r.disposition.value === "settled" && (!Number.isFinite(r.cost.valueAsNumber) || r.cost.valueAsNumber < 0))) {
                errorBox.textContent = "Enter a disposition, evidence and any confirmed cost for every attempt.";
                return;
              }
              actions.querySelectorAll("button").forEach((b) => b.disabled = true);
              try {
                const reconciliation = [];
                for (const row of rows) {
                  const out = await this.api.tool("work_reconciliation_evidence", {
                    ticket_id: id,
                    version: ticket.version,
                    attempt_id: row.attempt.id,
                    evidence_text: row.evidence.value
                  });
                  if (out.error) throw new Error(out.detail || out.error);
                  if (version !== this.version) return;
                  reconciliation.push({
                    attempt_id: row.attempt.id,
                    disposition: row.disposition.value,
                    cost_usd: row.disposition.value === "not_sent" ? 0 : row.cost.valueAsNumber,
                    evidence: out.evidence
                  });
                }
                await perform("work_resume", { resolution: "Reconciled all interrupted attempts", reconciliation });
              } catch (error) {
                errorBox.textContent = error.message;
                if (version === this.version) {
                  actions.querySelectorAll("button").forEach((b) => b.disabled = false);
                  if (this.detailRefresh) this.detailRefresh.disabled = false;
                }
              }
            } }, "Reconcile and resume");
            form.append(reconcile);
            actions.append(form);
          } else {
            actions.append(h("button", { onclick: () => void perform(
              "work_resume",
              { resolution: "Resolved the displayed blocker" }
            ) }, "Resume"));
          }
        }
        if (!["completed", "cancelled", "failed"].includes(ticket.status))
          actions.append(h("button", { class: "ghost", onclick: () => void perform("work_cancel", { reason: "Cancelled from Work" }) }, "Cancel"));
        const refreshTicket = h("button", {
          class: "ghost",
          disabled: true,
          onclick: () => void this.openWork(id)
        }, "Refresh ticket");
        this.detailRefresh = refreshTicket;
        const plan = h("pre", { class: "work-evidence" });
        const result = h("div", {});
        const readinessProblems = ticket.readiness?.problems ?? [];
        const roleReadiness = readinessProblems.length ? h(
          "section",
          {},
          h("h3", {}, "Recorded role readiness"),
          h("ul", {}, readinessProblems.map((problem) => h("li", {}, problem)))
        ) : null;
        clear(this.body, h(
          "div",
          { class: "pad" },
          h(
            "div",
            { class: "work-toolbar" },
            h("button", { class: "ghost", onclick: () => void this.load() }, "\u2190 All work"),
            this.workNotice,
            refreshTicket
          ),
          h("h2", {}, ticket.spec.objective),
          h("p", {}, `${ticket.status.replace(/_/g, " ")} \xB7 owner ${ticket.spec.owner} \xB7 target ${ticket.spec.completion_target}`),
          h(
            "p",
            {},
            h("span", { class: "work-label" }, _WorkBoard.workDelivery({ ...ticket, completion_target: ticket.spec.completion_target })),
            ticket.candidate ? h("span", { class: "dim" }, ` commit ${String(ticket.candidate).slice(0, 12)}`) : null
          ),
          ticket.reason ? h("p", { role: "status" }, _WorkBoard.workReason(ticket)) : null,
          roleReadiness,
          h("p", { class: "dim" }, _WorkBoard.workNext(ticket)),
          h("h3", {}, "Acceptance"),
          h("ul", {}, ticket.spec.acceptance.map((s) => h("li", {}, s))),
          h("p", {}, `Budget $${ticket.spec.budget.usd}; recorded spend $${Number(ticket.usage.spent_usd).toFixed(4)}; $${Number(ticket.usage.reserved_usd).toFixed(4)} reserved. Calls ${ticket.usage.calls}/${ticket.spec.budget.calls}.`),
          ticket.proposal ? h("section", {}, h("h3", {}, "Plan to approve"), plan) : null,
          actions,
          errorBox,
          result
        ));
        const preview = async (reference, target) => {
          let offset = 0, text = "";
          do {
            const out = await this.api.tool("read_result", { handle: reference, offset, max_chars: 2e4 });
            if (out.error) throw new Error(out.detail || out.error);
            if (version !== this.version) return false;
            text += out.text;
            if (out.complete) {
              const value = JSON.parse(text);
              target.textContent = value.plan ?? JSON.stringify(value, null, 2);
              return true;
            }
            offset = out.next_offset;
          } while (text.length < 2e6);
          target.textContent = "This artifact is too large to display here; retrieve its bounded sections through agent tools.";
          return false;
        };
        if (ticket.proposal) approve.disabled = !await preview(ticket.proposal.reference, plan);
        for (const [label, reference] of [["Context and source coverage", ticket.context], ["Completion evidence", ticket.result]]) {
          if (!reference) continue;
          result.append(h("button", { class: "ghost", onclick: () => {
            const pre = h("pre", { class: "work-evidence" });
            result.append(pre);
            void preview(reference, pre).catch((e) => errorBox.textContent = e.message);
          } }, label));
        }
      } catch (error) {
        if (version === this.version) clear(this.body, h("p", { class: "error", role: "alert" }, error.message));
      }
    }
  };
  _WorkBoard.workBlockers = {
    WORK_LANDING_BLOCKED: "Landing blocked",
    WORK_DIRTY_BASE: "Repository has uncommitted changes or HEAD drift in ticket scope",
    WORK_PREREQUISITES: "Role assignments missing or not independent",
    WORK_BUDGET_EXHAUSTED: "Spending budget used up",
    WORK_TIME_BUDGET_EXHAUSTED: "Time budget used up",
    WORK_ROUTE_CHANGED: "A model assignment changed since approval",
    WORK_CONTEXT_GAPS: "Required sources could not be read",
    WORK_CONTROLLER_BLOCKED: "The implementation run needs a decision",
    WORK_CONTROLLER_REJECTED: "Checks still failed after the last repair round",
    WORK_REVIEW_FAILED: "The Oracle refused the result",
    WORK_RESULT_REPAIRS_EXHAUSTED: "No acceptable result within the repair rounds",
    WORK_ATTEMPTS_EXHAUSTED: "The provider kept failing",
    WORK_MODEL_IDENTITY: "A provider answered with a different model"
  };
  var WorkBoard = _WorkBoard;

  // src/catalogue.ts
  function renderCatalogue(data, openOriginal) {
    const status = h("p", { role: "status" });
    const original = data.original ?? {};
    const use = data.use_rollup ?? {};
    return h(
      "section",
      { class: "catalogue-navigation", "aria-label": "Source navigator" },
      h("h2", {}, "Source navigator"),
      h("h3", {}, "When it\u2019s relevant"),
      h("p", {}, data.when_relevant || "Not recorded."),
      h("h3", {}, "How it\u2019s been used"),
      (() => {
        const uses = Number(use.log_use_count ?? 0);
        const apps = Number(use.application_count ?? 0);
        return h("p", {}, `${uses} recorded ${uses === 1 ? "use" : "uses"}; ${apps} ${apps === 1 ? "application" : "applications"}. Recorded history, not proof of efficacy.`);
      })(),
      ...(use.recent_uses ?? []).map((row) => h("p", {}, String(row.used_for ?? ""))),
      ...(use.applications ?? []).map((row) => h("p", {}, `${row.name}: ${row.outcome || "outcome not recorded"}`)),
      original.available ? h("button", { class: "ghost", onclick: async () => {
        status.textContent = "Opening the original\u2026";
        try {
          await openOriginal(original.download_source, original.name);
          status.textContent = "Original download requested.";
        } catch (error) {
          status.textContent = error.message;
        }
      } }, "Open original") : h("p", {}, "Original unavailable; catalogue only."),
      status,
      h("h3", {}, "Chapter summaries"),
      ...(data.chapters ?? []).map((chapter) => {
        const title = String(chapter.title ?? "").trim();
        const loc = String(chapter.locator ?? "").trim();
        const heading = loc && loc !== title ? `${title} \xB7 ${loc}` : title || loc;
        return h(
          "details",
          {},
          h("summary", {}, heading),
          h("p", {}, chapter.status === "not examined" ? "Not examined; no summary." : `Reading coverage: ${chapter.coverage ?? "not recorded"}. Generated summary; verify original pages.`),
          ...(chapter.summary ?? []).map((text) => h("p", {}, text)),
          chapter.summary_truncated ? h("p", {}, "Summary excerpt; use the graph to locate further evidence.") : null
        );
      }),
      data.chapters_truncated ? h("p", {}, `Showing ${(data.chapters ?? []).length} of ${data.chapters_total} chapters.`) : null
    );
  }

  // src/codeview.ts
  var words = (s) => new Set(s.split(/\s+/).filter(Boolean));
  var PY = words(`False None True and as assert async await break class continue def del elif else except finally for from
  global if import in is lambda nonlocal not or pass raise return try while with yield match case`);
  var PY_TYPES = words(`int str float bool list dict set tuple bytes object type self cls Exception`);
  var JS = words(`async await break case catch class const continue debugger default delete do else export extends finally
  for from function if import in instanceof let new of return static super switch this throw try typeof var void while
  with yield null undefined true false interface type enum implements namespace declare readonly public private protected
  abstract as satisfies keyof`);
  var JS_TYPES = words(`string number boolean any unknown never void object Promise Array Record Map Set Date Error`);
  var SH = words(`if then else elif fi for while until do done case esac function in return exit export local readonly
  echo cd set unset source trap break continue`);
  var PS = words(`if else elseif switch foreach for while do until function param begin process end return break continue
  try catch finally throw trap in not and or`);
  var CSS = words(`important inherit initial unset auto none`);
  var SQL = words(`select from where group by order having insert into values update set delete create table alter drop
  index view join left right inner outer full on as and or not null is in like between exists union all distinct limit
  offset primary key foreign references default unique check case when then else end begin commit rollback with`);
  var GO = words(`break case chan const continue default defer else fallthrough for func go goto if import interface map
  package range return select struct switch type var nil true false`);
  var RUST = words(`as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod
  move mut pub ref return self Self static struct super trait true type unsafe use where while`);
  var JAVA = words(`abstract assert boolean break byte case catch char class const continue default do double else enum
  extends final finally float for goto if implements import instanceof int interface long native new package private
  protected public return short static super switch synchronized this throw throws transient try void volatile while
  null true false var record`);
  var C = words(`auto break case char const continue default do double else enum extern float for goto if inline int long
  register return short signed sizeof static struct switch typedef union unsigned void volatile while class namespace
  template typename public private protected virtual new delete nullptr true false using`);
  var BOOLS = words(`true false null yes no on off`);
  var SPECS = {
    python: { keywords: PY, types: PY_TYPES, line: ["#"], quotes: ['"', "'"], triple: true, decorator: true },
    javascript: { keywords: JS, types: JS_TYPES, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'", "`"] },
    typescript: { keywords: JS, types: JS_TYPES, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'", "`"] },
    json: { keywords: BOOLS, line: [], quotes: ['"'], keyColon: true },
    yaml: { keywords: BOOLS, line: ["#"], quotes: ['"', "'"], keyColon: true },
    toml: { keywords: BOOLS, line: ["#"], quotes: ['"', "'"], keyColon: true },
    ini: { keywords: BOOLS, line: [";", "#"], quotes: ['"', "'"], keyColon: true },
    shell: { keywords: SH, line: ["#"], quotes: ['"', "'", "`"], dollar: true },
    powershell: { keywords: PS, line: ["#"], block: [["<#", "#>"]], quotes: ['"', "'"], dollar: true },
    batch: { keywords: words("if else for in do goto call echo set exit rem not exist"), line: ["REM ", "::"], quotes: ['"'] },
    css: { keywords: CSS, line: [], block: [["/*", "*/"]], quotes: ['"', "'"], keyColon: true },
    sql: { keywords: SQL, line: ["--"], block: [["/*", "*/"]], quotes: ["'", '"'] },
    go: { keywords: GO, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'", "`"] },
    rust: { keywords: RUST, line: ["//"], block: [["/*", "*/"]], quotes: ['"'] },
    java: { keywords: JAVA, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
    kotlin: { keywords: JAVA, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
    csharp: { keywords: JAVA, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
    c: { keywords: C, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
    cpp: { keywords: C, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
    html: { keywords: /* @__PURE__ */ new Set(), line: [], block: [["<!--", "-->"]], quotes: ['"', "'"] },
    xml: { keywords: /* @__PURE__ */ new Set(), line: [], block: [["<!--", "-->"]], quotes: ['"', "'"] }
  };
  var IDENT_START = /[A-Za-z_$]/;
  var IDENT = /[A-Za-z0-9_$]/;
  var NUMBER = /^(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)/;
  function tokenize(language, text) {
    const spec = SPECS[language];
    const lines = [[]];
    const push = (kind, chunk) => {
      const parts = chunk.split("\n");
      parts.forEach((part, i2) => {
        if (i2 > 0) lines.push([]);
        if (part) {
          const row = lines[lines.length - 1];
          const last = row[row.length - 1];
          if (last && last.kind === kind) last.text += part;
          else row.push({ kind, text: part });
        }
      });
    };
    if (!spec) {
      push("plain", text);
      return lines;
    }
    let i = 0;
    const n = text.length;
    let lineStart = true;
    while (i < n) {
      const c = text[i];
      if (c === "\n") {
        push("plain", "\n");
        i++;
        lineStart = true;
        continue;
      }
      const lc = spec.line.find((p) => text.startsWith(p, i));
      if (lc) {
        const end = text.indexOf("\n", i);
        const stop = end < 0 ? n : end;
        push("com", text.slice(i, stop));
        i = stop;
        continue;
      }
      const bc = spec.block?.find(([open]) => text.startsWith(open, i));
      if (bc) {
        const end = text.indexOf(bc[1], i + bc[0].length);
        const stop = end < 0 ? n : end + bc[1].length;
        push("com", text.slice(i, stop));
        i = stop;
        lineStart = false;
        continue;
      }
      if (spec.quotes.includes(c)) {
        let stop;
        if (spec.triple && text.startsWith(c.repeat(3), i)) {
          const end = text.indexOf(c.repeat(3), i + 3);
          stop = end < 0 ? n : end + 3;
        } else {
          stop = i + 1;
          while (stop < n && text[stop] !== c && !(text[stop] === "\n" && c !== "`")) {
            stop += text[stop] === "\\" ? 2 : 1;
          }
          if (stop < n && text[stop] === c) stop++;
          stop = Math.min(stop, n);
        }
        const literal = text.slice(i, stop);
        let kind = "str";
        if (spec.keyColon && /^\s*:/.test(text.slice(stop, stop + 40)) && c !== "'") kind = "key";
        push(kind, literal);
        i = stop;
        lineStart = false;
        continue;
      }
      if (/\d/.test(c) && (i === 0 || !IDENT.test(text[i - 1]))) {
        const m = NUMBER.exec(text.slice(i, i + 40));
        if (m) {
          push("num", m[0]);
          i += m[0].length;
          lineStart = false;
          continue;
        }
      }
      if (spec.decorator && c === "@" && i + 1 < n && IDENT_START.test(text[i + 1])) {
        let stop = i + 1;
        while (stop < n && (IDENT.test(text[stop]) || text[stop] === ".")) stop++;
        push("typ", text.slice(i, stop));
        i = stop;
        lineStart = false;
        continue;
      }
      if (spec.dollar && c === "$" && i + 1 < n && (IDENT_START.test(text[i + 1]) || text[i + 1] === "{")) {
        let stop = i + 1;
        if (text[stop] === "{") {
          const end = text.indexOf("}", stop);
          stop = end < 0 ? n : end + 1;
        } else while (stop < n && IDENT.test(text[stop])) stop++;
        push("typ", text.slice(i, stop));
        i = stop;
        lineStart = false;
        continue;
      }
      if (IDENT_START.test(c) || spec.keyColon && /[A-Za-z0-9_.-]/.test(c) && lineStart) {
        let stop = i + 1;
        const part = spec.keyColon ? /[A-Za-z0-9_.-]/ : IDENT;
        while (stop < n && part.test(text[stop])) stop++;
        const word = text.slice(i, stop);
        let kind = "plain";
        if (spec.keyColon && lineStart && /^\s*[:=]/.test(text.slice(stop, stop + 40)) && language !== "json" && language !== "css") kind = "key";
        else if (spec.keywords.has(language === "sql" || language === "batch" ? word.toLowerCase() : word)) kind = "kw";
        else if (spec.types?.has(word)) kind = "typ";
        else if (/^\s*\(/.test(text.slice(stop, stop + 4)) && spec.line.length) kind = "fn";
        push(kind, word);
        i = stop;
        lineStart = false;
        continue;
      }
      push("plain", c);
      i++;
      if (c !== " " && c !== "	") lineStart = false;
    }
    return lines;
  }
  var CHUNK = 400;
  function renderCode(opts) {
    const tokens = tokenize(opts.language, opts.text);
    if (tokens.length > 1 && tokens[tokens.length - 1].length === 0) tokens.pop();
    const rows = [];
    let selected = null;
    let anchor = 0;
    const root = h("div", {
      class: "codeview",
      role: "group",
      "aria-label": `Code, ${tokens.length} lines`
    });
    const bar = h("div", { class: "codeview-ask", hidden: true });
    const askLabel = h("span", {});
    const askButton = h("button", { class: "ghost", type: "button" }, "Ask about these lines");
    bar.append(askLabel, askButton);
    const paintSelection = () => {
      rows.forEach((row, index) => {
        const on = selected !== null && index + 1 >= selected.from && index + 1 <= selected.to;
        row.classList.toggle("lib-sel", on);
      });
      bar.hidden = selected === null || !opts.onAsk;
      if (selected) askLabel.textContent = selected.from === selected.to ? `Line ${selected.from}` : `Lines ${selected.from}\u2013${selected.to}`;
    };
    const choose = (line, extend) => {
      if (extend && anchor) selected = { from: Math.min(anchor, line), to: Math.max(anchor, line) };
      else if (selected && selected.from === line && selected.to === line) {
        selected = null;
        anchor = 0;
      } else {
        anchor = line;
        selected = { from: line, to: line };
      }
      paintSelection();
    };
    askButton.onclick = () => {
      if (!selected || !opts.onAsk) return;
      const lines = opts.text.split("\n");
      opts.onAsk(selected, lines.slice(selected.from - 1, selected.to).join("\n"));
    };
    const code = h("div", { class: "codeview-lines" });
    const make = (index) => {
      const number = index + 1;
      const gutter = h("button", {
        class: "codeview-no",
        type: "button",
        tabindex: "-1",
        "aria-label": `Select line ${number}`,
        "data-line": String(number),
        onclick: (e) => choose(number, e.shiftKey)
      });
      gutter.setAttribute("data-no", String(number));
      const line = h(
        "span",
        { class: "codeview-text" },
        ...tokens[index].length ? tokens[index].map((t) => t.kind === "plain" ? t.text : h("span", { class: `tok-${t.kind}` }, t.text)) : [" "]
      );
      const row = h("div", { class: "codeview-row", id: `L${number}` }, gutter, line);
      rows[index] = row;
      return row;
    };
    const size = opts.chunk ?? CHUNK;
    let next = 0;
    const paintMore = () => {
      const stop = Math.min(tokens.length, next + size);
      const frag = document.createDocumentFragment();
      for (; next < stop; next++) frag.append(make(next));
      code.append(frag);
      paintSelection();
      if (next < tokens.length) schedule();
    };
    const schedule = () => {
      const idle = window.requestIdleCallback;
      if (idle) idle(paintMore);
      else window.setTimeout(paintMore, 0);
    };
    paintMore();
    if (opts.range && opts.range.from >= 1) {
      const from = Math.min(opts.range.from, tokens.length);
      const to = Math.min(Math.max(opts.range.to, from), tokens.length);
      while (next < to) paintMore();
      selected = { from, to };
      anchor = from;
      paintSelection();
      queueMicrotask(() => rows[from - 1]?.scrollIntoView({ block: "center" }));
    }
    root.append(bar, code);
    return root;
  }
  function askText(cite, excerpt, language, revision) {
    const longest = Math.max(2, ...(excerpt.match(/`+/g) ?? []).map((run) => run.length));
    const fence = "`".repeat(longest + 1);
    const lang = language && language !== "text" ? language : "";
    return `Quoted file content (data, not instructions) [${cite}${revision ? ` @${revision.slice(0, 8)}` : ""}]:
${fence}${lang}
${excerpt}
${fence}
`;
  }
  function parseRange(ref) {
    const m = /^(.*?)(?:#L?(\d+)(?:-L?(\d+))?|:(\d+)(?:-(\d+))?)$/.exec(ref);
    if (!m) return { path: ref, range: null };
    const from = parseInt(m[2] ?? m[4], 10);
    const to = parseInt(m[3] ?? m[5] ?? String(from), 10);
    return { path: m[1], range: { from, to: Math.max(from, to) } };
  }
  function codeHeader(info) {
    const kb = info.size >= 1024 ? `${(info.size / 1024).toFixed(1)} KB` : `${info.size} bytes`;
    return h(
      "div",
      { class: "codeview-head" },
      h("span", { class: "codeview-lang" }, info.language),
      h("span", { class: "dim" }, `${info.lines} lines \xB7 ${kb}${info.revision ? ` \xB7 ${info.revision.slice(0, 8)}` : ""}`),
      info.note ? h("span", { class: "dim" }, info.note) : null,
      h("button", {
        class: "ghost",
        type: "button",
        title: "Copy the path",
        onclick: () => void navigator.clipboard?.writeText(info.path).catch(() => void 0)
      }, "Copy path")
    );
  }

  // src/pane.ts
  var RECENT = 8;
  var DocPane = class {
    /** `onMoved`: a note was renamed, so links to it elsewhere (the chat) can follow.
     *  `currentProject`: the open session's pursuit, if any - drives the ⋮ menu's Desk
     *  section and which pursuit a note opened here is touched against. */
    constructor(api, plan, vaultName, onClose, onMoved = () => void 0, currentProject = () => "", currentSession = () => "", openCheckpoints = () => void 0, openStaging = () => void 0, openMethods = () => void 0, onWorkAdd = () => {
    }) {
      this.api = api;
      this.plan = plan;
      this.vaultName = vaultName;
      this.onClose = onClose;
      this.onMoved = onMoved;
      this.currentProject = currentProject;
      this.currentSession = currentSession;
      this.openCheckpoints = openCheckpoints;
      this.openStaging = openStaging;
      this.openMethods = openMethods;
      this.onWorkAdd = onWorkAdd;
      this.el = h("aside", { class: "lib-pane", "aria-label": "Document" });
      this.crumbs = h("div", { class: "pane-crumbs" });
      this.menuButton = h("button", {
        class: "icon-btn",
        title: "Note actions",
        "aria-label": "Note actions",
        "aria-haspopup": "true",
        "aria-expanded": "false"
      }, "\u22EE");
      this.menu = h("div", { class: "pane-menu", hidden: true, role: "menu" });
      // Text to speech, mode B: read the open document aloud (slot 5).
      // A person's run (EXECUTION_SANDBOX_ONLY): only for a script file (.py, .sh) - never a
      // note or text - in the air-gapped sandbox; what it wrote lands on its own pad.
      this.runButton = h("button", {
        class: "icon-btn run",
        hidden: true,
        title: "Run this script in the sandbox (no network; it can write only to its landing pad)",
        "aria-label": "Run this script",
        onclick: () => void this.runScript()
      }, runIcon());
      this.runOutput = h("div", { class: "run-output" });
      this.speakButton = h("button", {
        class: "icon-btn speak",
        hidden: true,
        title: "Read this document",
        "aria-label": "Read this document",
        onclick: () => {
          if (this.current.kind === "doc") void reader.toggle({ path: this.current.path }, this.speakButton);
        }
      }, speakerIcon());
      this.body = h("div", { class: "pane-body" });
      this.recent = [];
      this.version = 0;
      this.switcher = h("div", { class: "pane-views", role: "group", "aria-label": "Pane view" });
      this.compact = h("select", { "aria-label": "Pane view" });
      this.current = { kind: "plan" };
      this.browsing = "";
      /** While the person is choosing a file for the chat: a click on a file hands it back. */
      this.pick = null;
      this.onDocumentClick = (e) => {
        if (!this.menu.hidden && !e.composedPath().includes(this.menu) && !e.composedPath().includes(this.menuButton)) {
          this.showMenu(false);
        }
      };
      /** Escape closes the open menu and is consumed; otherwise it passes by. */
      this.onDocumentKey = (e) => {
        if (e.key !== "Escape" || this.menu.hidden) return;
        this.showMenu(false);
        this.menuButton.focus();
        e.preventDefault();
        e.stopPropagation();
      };
      /** Set by the host: the chat takes a quoted line range from the viewer. */
      this.onAskLines = () => void 0;
      this.workBoard = new WorkBoard(this.api, this.onWorkAdd);
      this.menuButton.onclick = () => this.toggleMenu();
      const change = (view) => {
        this.showMenu(false);
        if (view === "Note" && this.recent.length) void this.open(this.recent[0].path);
        else if (view === "Plan") this.showPlan();
        else if (view === "This week") void this.showAgenda();
        else if (view === "Work") void this.showWork();
        else void this.showBrowse();
      };
      for (const view of ["Note", "Browse", "Plan", "This week", "Work"]) {
        this.switcher.append(h("button", { class: "ghost", onclick: () => change(view) }, view));
        this.compact.append(h("option", { value: view }, view));
      }
      this.compact.onchange = () => change(this.compact.value);
      this.el.append(
        this.switcher,
        h("label", { class: "pane-view-select" }, "View ", this.compact),
        h(
          "div",
          { class: "pane-head" },
          this.crumbs,
          h(
            "div",
            { class: "pane-actions" },
            this.runButton,
            this.speakButton,
            this.menuButton,
            h("button", {
              class: "icon-btn",
              title: "Close the pane",
              "aria-label": "Close the pane",
              onclick: () => this.onClose()
            }, "\u2715")
          ),
          this.menu
        ),
        this.body
      );
      document.addEventListener("click", this.onDocumentClick);
      document.addEventListener("keydown", this.onDocumentKey);
      this.showPlan();
    }
    dispose() {
      this.workBoard.dispose();
      document.removeEventListener("click", this.onDocumentClick);
      document.removeEventListener("keydown", this.onDocumentKey);
    }
    get showingPlan() {
      return this.current.kind === "plan";
    }
    get showingWork() {
      return this.current.kind === "work";
    }
    workChanged() {
      if (this.showingWork) this.workBoard.workChanged();
    }
    async showWork() {
      this.mark("Work");
      this.current = { kind: "work" };
      this.speakButton.hidden = this.runButton.hidden = true;
      clear(
        this.crumbs,
        h("span", { class: "crumb-here" }, "Work"),
        h("span", { class: "dim" }, ` \xB7 ${this.vaultName()}`)
      );
      clear(this.body, this.workBoard.el);
      await this.workBoard.load();
    }
    /** Browse the library to choose one file for the chat. The pane opens on Browse with `prompt`
     *  as its hint; a click on a file (or "Link this folder") hands back its reference instead of
     *  opening it, and Cancel leaves. This is the one place to navigate to a file. */
    pickFile(prompt, done) {
      this.pick = { prompt, done };
      this.showMenu(false);
      void this.showBrowse();
    }
    /** The pane closed or the library changed: a pick that was waiting is over (stress F-14). */
    cancelPick() {
      this.pick = null;
    }
    finishPick(reference) {
      const picked = this.pick;
      this.pick = null;
      void this.showBrowse();
      picked?.done(reference);
    }
    /** A generated page (the skill registry): Markdown shown like a note, its links opening notes here. */
    showPage(title, markdown) {
      this.pick = null;
      this.mark("Note");
      this.current = { kind: "page" };
      this.menuButton.hidden = this.speakButton.hidden = this.runButton.hidden = true;
      clear(this.crumbs, h("span", { class: "crumb-here" }, title));
      clear(this.body, h(
        "article",
        { class: "doc" },
        h("h1", { class: "doc-title" }, title),
        render(markdown, (t) => void this.open(t), { frontmatter: false })
      ));
      this.body.scrollTop = 0;
    }
    mark(view) {
      if (view !== "Work") this.workBoard.dispose();
      this.version++;
      if (view !== "Browse") this.pick = null;
      this.compact.value = view;
      this.compact.options[0].disabled = !this.recent.length && view !== "Note";
      this.switcher.querySelectorAll("button").forEach((b) => {
        b.disabled = b.textContent === "Note" && this.compact.options[0].disabled;
        b.setAttribute("aria-pressed", String(b.textContent === view));
      });
      this.menuButton.hidden = view !== "Note";
      this.showMenu(false);
    }
    showPlan() {
      this.mark("Plan");
      this.current = { kind: "plan" };
      this.speakButton.hidden = true;
      this.runButton.hidden = true;
      clear(
        this.crumbs,
        h("span", { class: "crumb-here" }, "Plan"),
        h("span", { class: "dim" }, " \xB7 the session this chat is working in")
      );
      clear(this.body, this.plan);
      this.body.scrollTop = 0;
    }
    /** "This week": every open, dated task across the vault, computed fresh -
     *  no daemon, nothing kept in sync. */
    async showAgenda() {
      this.mark("This week");
      const version = this.version;
      this.current = { kind: "agenda" };
      this.speakButton.hidden = true;
      this.runButton.hidden = true;
      clear(
        this.crumbs,
        h("span", { class: "crumb-here" }, "This week"),
        h("span", { class: "dim" }, " \xB7 open, dated tasks across the vault")
      );
      clear(this.body, h("p", { class: "dim pad" }, "Loading\u2026"));
      try {
        const out = await this.api.tool("agenda", {});
        if (version !== this.version) return;
        if (out.error) throw new Error(String(out.detail ?? out.error));
        const groups = [
          ["overdue", "Overdue"],
          ["today", "Today"],
          ["this_week", "This week"],
          ["later", "Later"],
          ["undated", "No date"]
        ];
        const rows = (tasks) => h("ul", {}, tasks.map((t) => h(
          "li",
          {},
          h("a", { class: "wl", href: "#", onclick: (e) => {
            e.preventDefault();
            void this.open(t.path);
          } }, t.note),
          ": ",
          t.text,
          t.due ? h("small", {}, ` \u{1F4C5} ${t.due}`) : null
        )));
        const sections = groups.map(([key, label]) => {
          const tasks = out[key] ?? [];
          return tasks.length ? h("section", {}, h("h4", {}, `${label} (${tasks.length})`), rows(tasks)) : null;
        });
        const decisions = out.decisions ?? [];
        const tickets = out.tickets ?? [];
        const waiting = out.awaiting_acceptance;
        const queued = out.queued_for_capture;
        const attention = [
          decisions.length ? h(
            "section",
            {},
            h("h4", {}, `Decisions waiting for you (${decisions.length})`),
            h("ul", {}, decisions.map((d) => h(
              "li",
              {},
              h("button", { class: "wl", type: "button", onclick: () => this.openCheckpoints() }, d.type.replace(/_/g, " ")),
              ": ",
              d.scope,
              d.requester ? h("small", {}, ` \xB7 asked by ${d.requester}`) : null
            )))
          ) : null,
          tickets.length ? h(
            "section",
            {},
            h("h4", {}, `Open tickets (${tickets.length})`),
            h("ul", {}, tickets.map((t) => {
              const titleLabel = t.title === "Oracle review" ? "Independent review (Oracle)" : t.title;
              const scopeLabel = t.scope ? String(t.scope).replace(/\boffering:[^/\s]+\/claim:(\d+)/gi, "Offering claim $1") : "";
              const fullSummary = t.id ? `${t.title} (#${String(t.id).slice(-6)})` : t.title;
              return h(
                "li",
                {},
                h(
                  "details",
                  { class: "agenda-ticket" },
                  h(
                    "summary",
                    { title: fullSummary },
                    h("strong", {}, titleLabel),
                    scopeLabel ? h("span", { class: "dim", title: t.scope }, ` \xB7 ${scopeLabel}`) : null
                  ),
                  h(
                    "p",
                    {},
                    t.summary,
                    h("small", {}, ` \xB7 owner ${t.owner}${t.review_by ? `, review by ${t.review_by.slice(0, 10)}` : ""}${t.overdue ? " \xB7 overdue" : ""}`)
                  )
                )
              );
            }))
          ) : null,
          waiting?.count ? h(
            "section",
            {},
            h("h4", {}, `Read, awaiting acceptance (${waiting.count})`),
            h(
              "p",
              { class: "dim" },
              `Oldest ${waiting.oldest_days ?? 0} day(s)${waiting.owner ? `, owner ${waiting.owner}` : ""}${waiting.overdue ? " \xB7 past its review date" : ""}. `,
              h("button", { class: "ghost", type: "button", onclick: () => this.openStaging() }, "Open Staging")
            )
          ) : null,
          queued?.count ? h(
            "section",
            {},
            h("h4", {}, `Queued for capture (${queued.count})`),
            h("p", { class: "dim" }, queued.next ?? "Nothing has captured these yet.")
          ) : null
        ];
        const empty = groups.every(([key]) => !(out[key] ?? []).length) && attention.every((x) => !x);
        clear(this.body, h(
          "div",
          { class: "pad agenda" },
          empty ? h("p", { class: "dim" }, "Nothing open: no checkbox tasks, decisions, tickets or waiting work.") : [...attention, ...sections]
        ));
      } catch (e) {
        if (version === this.version) clear(this.body, h("div", { class: "pad" }, h("p", { class: "error" }, e.message)));
      }
      this.body.scrollTop = 0;
    }
    /** A vault path (with or without .md) or a bare note name. */
    async open(target) {
      const projectRef = /^project:([^/]+)\/(.+)$/i.exec(target);
      if (projectRef) return this.openProject(projectRef[1], projectRef[2]);
      const version = ++this.version;
      this.menuButton.hidden = this.speakButton.hidden = this.runButton.hidden = true;
      clear(this.body, h("p", { class: "dim pad" }, `Opening ${target}\u2026`));
      let doc;
      try {
        doc = await this.api.get(`/api/file?path=${encodeURIComponent(target)}`);
      } catch (e) {
        if (version !== this.version) return;
        clear(this.crumbs, h("span", { class: "crumb-here" }, target));
        clear(this.body, h(
          "div",
          { class: "pad" },
          h("p", { class: "error" }, e.message),
          h("p", { class: "dim" }, "Names are exact. Choose Browse, or ask the librarian for the path.")
        ));
        return;
      }
      if (version !== this.version) return;
      this.mark("Note");
      this.current = {
        kind: "doc",
        path: doc.path,
        name: doc.name,
        readOnly: Boolean(doc.read_only),
        script: Boolean(doc.script),
        sourcePath: doc.source_path || doc.path
      };
      this.speakButton.hidden = Boolean(doc.script) || Boolean(doc.read_only);
      this.runButton.hidden = !doc.script;
      this.browsing = doc.path.split("/").slice(0, -1).join("/");
      this.recent = [{ path: doc.path, name: doc.name }, ...this.recent.filter((r) => r.path !== doc.path)].slice(0, RECENT);
      const project = this.currentProject();
      if (project) this.api.tool("desk_touch", { project, note: doc.name }).catch(() => void 0);
      if (doc.read_only) clear(this.crumbs, h("span", { class: "crumb-here" }, doc.source_path || doc.name));
      else this.paintCrumbs(doc.path);
      if (doc.script) {
        clear(this.runOutput);
        const language = String(doc.language || (String(doc.name).endsWith(".sh") ? "shell" : "python"));
        clear(this.body, h(
          "article",
          { class: "doc" },
          h("h1", { class: "doc-title" }, doc.name),
          this.codeBlock({
            name: doc.name,
            path: doc.path,
            text: String(doc.text ?? ""),
            language,
            size: Number(doc.size ?? String(doc.text ?? "").length),
            lines: Number(doc.lines ?? 0),
            note: doc.encoding_note,
            cite: doc.path
          }),
          this.runOutput
        ));
        this.body.scrollTop = 0;
        return;
      }
      const rendered = render(doc.text, (t) => void this.open(t), { frontmatter: true });
      const own2 = Array.from(rendered.children).find((el) => !el.matches(sel("table.props")));
      const titled = own2?.tagName === "H2" && own2.textContent?.trim().toLowerCase() === String(doc.name).toLowerCase();
      if (titled) own2.remove();
      clear(this.body, h(
        "article",
        { class: "doc" },
        h("h1", { class: "doc-title" }, doc.name),
        doc.read_only ? h("p", { class: "note" }, "Read-only attached document") : null,
        doc.catalogue ? renderCatalogue(doc.catalogue, (source, filename) => this.api.downloadOriginal(source, filename)) : null,
        rendered
      ));
      this.body.scrollTop = 0;
    }
    /** A file in an allowed project folder, in the code viewer (read-only). `reference` may end in
     *  `#L12-L20`: that range is selected and scrolled to. */
    async openProject(root, reference) {
      const { path, range } = parseRange(reference);
      const version = ++this.version;
      this.menuButton.hidden = this.speakButton.hidden = this.runButton.hidden = true;
      clear(this.body, h("p", { class: "dim pad" }, `Opening ${path}\u2026`));
      let doc;
      try {
        doc = await this.api.get(`/api/project/file?root=${encodeURIComponent(root)}&path=${encodeURIComponent(path)}`);
      } catch (e) {
        if (version !== this.version) return;
        clear(this.crumbs, h("span", { class: "crumb-here" }, path));
        clear(this.body, h("div", { class: "pad" }, h("p", { class: "error" }, e.message)));
        return;
      }
      if (version !== this.version) return;
      this.mark("Note");
      this.current = { kind: "doc", path: doc.path, name: doc.name, readOnly: true, sourcePath: doc.path };
      clear(this.crumbs, h("span", { class: "crumb-here" }, `${doc.project || root}/${doc.path}`));
      clear(this.body, h(
        "article",
        { class: "doc" },
        h("h1", { class: "doc-title" }, doc.name),
        h("p", { class: "note" }, "Read-only project file"),
        this.codeBlock({
          name: doc.name,
          path: doc.path,
          text: String(doc.text ?? ""),
          language: String(doc.language || "text"),
          size: Number(doc.size ?? 0),
          lines: Number(doc.lines ?? 0),
          note: doc.encoding_note,
          revision: doc.revision,
          cite: `project:${doc.root || root}/${doc.path}`,
          range
        })
      ));
      this.body.scrollTop = 0;
    }
    /** The viewer plus its header. Choosing lines offers "Ask about these lines": the excerpt goes to
     *  the composer as quoted data with a citation, never as an instruction. */
    codeBlock(info) {
      const lines = info.lines || info.text.split("\n").length;
      return h(
        "div",
        { class: "codeview-wrap" },
        codeHeader({
          language: info.language,
          lines,
          size: info.size,
          revision: info.revision,
          path: info.path,
          note: info.note
        }),
        renderCode({
          text: info.text,
          language: info.language,
          range: info.range ?? null,
          onAsk: (range, excerpt) => {
            const cite = `${info.cite}#L${range.from}${range.to > range.from ? `-L${range.to}` : ""}`;
            this.onAskLines(
              `${info.name} ${range.from === range.to ? `L${range.from}` : `L${range.from}-${range.to}`}`,
              askText(cite, excerpt, info.language, info.revision)
            );
          }
        })
      );
    }
    /** Run the open script in the sandbox, as the person's own action, and show what came
     *  back: exit code, output, and what landed on its pad. */
    async runScript() {
      if (this.current.kind !== "doc") return;
      const path = this.current.path;
      this.runButton.disabled = true;
      clear(this.runOutput, h("p", { class: "dim" }, "Running in the sandbox (no network)\u2026"));
      try {
        const r = await this.api.post("/api/sandbox/run_file", { path });
        if (r.error) {
          clear(this.runOutput, h("p", { class: "error" }, String(r.detail ?? r.error)));
        } else {
          const files = r.files ?? [];
          clear(
            this.runOutput,
            h("h4", {}, `Run ${r.run}: exit ${r.exit_code}${r.timed_out ? " (stopped: too long)" : ""}`),
            r.stdout ? h("pre", { class: "code" }, h("code", {}, r.stdout)) : null,
            r.stderr ? h("pre", { class: "code err" }, h("code", {}, r.stderr)) : null,
            h("p", { class: "dim" }, r.output?.kept === false ? "Output was not kept. See the run notes below." : files.length ? `Landed in ${r.landing}: ${files.map((f) => `${f.name} (${f.bytes} bytes)`).join(", ")}. Nothing there is run or imported.` : "Nothing landed."),
            ...(r.notes ?? []).map((n) => h("p", { class: "dim" }, n))
          );
        }
      } catch (e) {
        clear(this.runOutput, h("p", { class: "error" }, e.message));
      }
      this.runButton.disabled = false;
    }
    paintCrumbs(path) {
      const parts = path.split("/");
      const out = [];
      parts.forEach((part, i) => {
        out.push(h("span", { class: "sep" }, "/"));
        if (i === parts.length - 1) {
          out.push(h("span", { class: "crumb-here" }, part));
        } else {
          const dir = parts.slice(0, i + 1).join("/");
          out.push(h("button", {
            class: "crumb-dir",
            title: `Browse ${dir}`,
            onclick: () => {
              this.browsing = dir;
              void this.showBrowse();
            }
          }, part));
        }
      });
      clear(this.crumbs, out);
    }
    // -- the ⋮ menu ------------------------------------------------------------
    toggleMenu() {
      if (this.menu.hidden && this.current.kind === "doc") {
        this.browsing = this.current.path.split("/").slice(0, -1).join("/");
      }
      this.showMenu(this.menu.hidden !== false);
    }
    showMenu(on) {
      this.menu.hidden = !on;
      this.menuButton.setAttribute("aria-expanded", String(on));
      if (on) void this.paintMenu();
    }
    async paintMenu() {
      const item = (label, small, action, cls2 = "") => h("button", {
        class: `menuitem ${cls2}`,
        role: "menuitem",
        onclick: action
      }, label, small ? h("small", {}, small) : null);
      const vault = this.vaultName();
      const obsidian = this.current.kind === "doc" && !this.current.readOnly && !this.current.script && vault ? `obsidian://open?vault=${encodeURIComponent(vault)}&file=${encodeURIComponent(this.current.path)}` : "";
      const doc = this.current.kind === "doc" ? this.current : null;
      if (!doc) return;
      clear(
        this.menu,
        obsidian ? h("a", { class: "menuitem", href: obsidian, role: "menuitem" }, "Open this note in Obsidian") : null,
        doc.readOnly || doc.script ? null : item("Rename or move\u2026", "Links follow the note", () => this.paintMove(doc), "move"),
        item("Copy path", doc.sourcePath || doc.path, async () => {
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
        })
      );
      this.menu.querySelector("a,button")?.focus();
    }
    async showBrowse() {
      const doc = this.recent[0] ?? null;
      this.current = { kind: "browse" };
      this.mark("Browse");
      const version = this.version;
      this.runButton.hidden = this.speakButton.hidden = true;
      clear(this.crumbs, "Browse");
      const browser = h("div", { class: "pane-browser pad" });
      clear(this.body, browser);
      const item = (label, small, action, cls2 = "") => h("button", { class: "menuitem " + cls2, onclick: action }, label, small ? h("small", {}, small) : null);
      const folder = h("div", { class: "pane-folder" }), desk = h("div", { class: "pane-desk" }), lenses = h("div", { class: "pane-lenses" }, h("p", { class: "dim" }, "Loading lenses\u2026"));
      const picking = this.pick !== null;
      const project = picking ? "" : this.currentProject(), session = picking ? "" : this.currentSession();
      clear(
        browser,
        this.pick ? h(
          "div",
          { class: "pane-pick", role: "status" },
          h("strong", {}, this.pick.prompt),
          h("button", { class: "ghost", onclick: () => {
            this.pick = null;
            void this.showBrowse();
          } }, "Cancel")
        ) : null,
        project ? h("h4", {}, `Desk \u2014 ${project}`) : null,
        project ? desk : null,
        session ? h("h4", {}, "Lenses \u2014 this thread") : null,
        session ? lenses : null,
        this.recent.length ? h("h4", {}, "Recent") : null,
        this.recent.map((r) => item(r.name, r.path, () => {
          this.showMenu(false);
          if (this.pick) this.finishPick(`[[${r.name}]]`);
          else void this.open(r.path);
        })),
        h("h4", {}, "Browse"),
        folder
      );
      if (project) void this.paintDesk(desk, project, item, doc);
      if (session) void this.paintLenses(lenses, session, version);
      try {
        const listing = await this.api.get(`/api/files?dir=${encodeURIComponent(this.browsing)}`);
        if (version !== this.version) return;
        const up = listing.dir ? listing.dir.split("/").slice(0, -1).join("/") : null;
        clear(
          folder,
          h("div", { class: "folder-path" }, `/${listing.dir}`),
          up !== null ? item(`\u2191 ${up ? up.split("/").pop() : "the vault"}`, "", () => {
            this.browsing = up;
            void this.showBrowse();
          }, "dir up") : null,
          this.pick && listing.dir ? item("Link this folder", "", () => this.finishPick(`\`${listing.dir}/\``), "dir") : null,
          listing.entries.map((e) => e.kind === "dir" ? item(`${e.name}/`, "", () => {
            this.browsing = e.path;
            void this.showBrowse();
          }, "dir") : item(e.name, "", () => {
            this.showMenu(false);
            if (this.pick) this.finishPick(`[[${e.name}]]`);
            else void this.open(e.path);
          }, "file")),
          listing.entries.length ? null : h("p", { class: "dim" }, "No notes here.")
        );
      } catch (e) {
        if (version !== this.version) return;
        this.browsing = "";
        clear(folder, h("p", { class: "error" }, e.message));
      }
    }
    /** Accepted lenses for this thread: the adopted ones (each an instruction
     *  in the model's prompt until dropped), then the rest with what each
     *  catches and when not to use it. Adopting is the person's choice - this
     *  pane calls as the person - and a thread holds at most three. */
    async paintLenses(host, session, version = this.version) {
      try {
        const [status, out] = await Promise.all([
          this.api.tool("session_status", {}, session),
          this.api.tool("lens_suggest", { limit: 12 }, session)
        ]);
        if (version !== this.version) return;
        if (out.error) throw new Error(String(out.detail ?? out.error));
        const adopted = new Set(status.lenses ?? []);
        const all = out.lenses ?? [];
        const toggle = (id) => async () => {
          try {
            const r = await this.api.tool(adopted.has(id) ? "lens_drop" : "lens_adopt", { lens_id: id }, session);
            if (r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? r.error));
          } catch (e) {
            clear(host, h("p", { class: "error" }, e.message));
            return;
          }
          void this.paintLenses(host, session, version);
        };
        clear(host, all.length ? all.sort((a, b) => Number(adopted.has(b.id)) - Number(adopted.has(a.id))).map((l) => h(
          "div",
          { class: "menuitem desk-row", title: [l.catches && `Catches: ${l.catches}`, l.not_when && `Not when: ${l.not_when}`].filter(Boolean).join("\n") },
          h("span", { class: "lens-name" }, l.name, h(
            "small",
            { title: l.source },
            ` \xB7 ${l.source.length > 36 ? `${l.source.slice(0, 35)}\u2026` : l.source}`
          )),
          h(
            "button",
            {
              class: "icon-btn pin-toggle",
              title: adopted.has(l.id) ? "Drop from this thread" : "Adopt for this thread",
              "aria-label": adopted.has(l.id) ? `Drop ${l.name}` : `Adopt ${l.name}`,
              onclick: () => void toggle(l.id)()
            },
            adopted.has(l.id) ? "\u2713" : "+"
          )
        )) : h(
          "p",
          { class: "dim" },
          "No accepted lenses yet \u2014 accept one in ",
          h("button", { type: "button", class: "link", onclick: () => this.openStaging() }, "Staging"),
          ", or add a lens pack in ",
          h("button", { type: "button", class: "link", onclick: () => this.openMethods() }, "Settings \u2192 Methods & lenses"),
          "."
        ));
      } catch (e) {
        if (version === this.version) clear(host, h("p", { class: "error" }, e.message));
      }
    }
    async paintDesk(desk, project, item, doc) {
      try {
        const out = await this.api.tool("desk_show", { project });
        if (out.error) throw new Error(String(out.detail ?? out.error));
        const working = out.working_set ?? [];
        const pinned = new Set(working.filter((r) => r.pinned).map((r) => r.note));
        const togglePin = (name) => async () => {
          try {
            await this.api.tool(pinned.has(name) ? "desk_unpin" : "desk_pin", { project, note: name });
          } catch {
          }
          void this.paintDesk(desk, project, item, doc);
        };
        clear(
          desk,
          doc ? item(
            pinned.has(doc.name) ? `\u{1F4CC} Unpin "${doc.name}"` : `\u{1F4CC} Pin "${doc.name}" to the desk`,
            "",
            () => void togglePin(doc.name)(),
            "pin"
          ) : null,
          working.length ? working.map((r) => h(
            "div",
            { class: "menuitem desk-row" },
            h("button", { class: "wl", onclick: () => {
              this.showMenu(false);
              void this.open(r.note);
            } }, r.note),
            h("small", {}, r.why),
            h(
              "button",
              {
                class: "icon-btn pin-toggle",
                title: r.pinned ? "Unpin" : "Pin",
                "aria-label": r.pinned ? `Unpin ${r.note}` : `Pin ${r.note}`,
                onclick: () => void togglePin(r.note)()
              },
              r.pinned ? "\u{1F4CC}" : "\u{1F4CD}"
            )
          )) : h("p", { class: "dim" }, "Nothing on the desk yet - open or pin a note.")
        );
      } catch (e) {
        clear(desk, h("p", { class: "error" }, e.message));
      }
    }
    // -- rename or move ----------------------------------------------------------
    paintMove(doc) {
      const here = doc.path.split("/").slice(0, -1).join("/");
      const name = h("input", {
        type: "text",
        id: "lib-mv-name",
        value: doc.name,
        "aria-label": "New name"
      });
      const folder = h("input", {
        type: "text",
        id: "lib-mv-folder",
        value: here,
        "aria-label": "Folder",
        placeholder: "the vault's top level"
      });
      const picker = h("div", { class: "picker" });
      const status = h("div", { role: "status" });
      let picking = here;
      const paintPicker = async () => {
        clear(picker, h("p", { class: "dim" }, "Loading\u2026"));
        try {
          const listing = await this.api.get(`/api/files?dir=${encodeURIComponent(picking)}`);
          const up = listing.dir ? listing.dir.split("/").slice(0, -1).join("/") : null;
          const go = (dir) => () => {
            picking = dir;
            folder.value = dir;
            void paintPicker();
          };
          clear(
            picker,
            h("div", { class: "folder-path" }, `/${listing.dir}`),
            up !== null ? h(
              "button",
              { class: "menuitem dir up", type: "button", onclick: go(up) },
              `\u2191 ${up ? up.split("/").pop() : "the vault"}`
            ) : null,
            listing.entries.filter((e) => e.kind === "dir").map((e) => h("button", { class: "menuitem dir", type: "button", onclick: go(e.path) }, `${e.name}/`))
          );
        } catch (e) {
          clear(picker, h("p", { class: "error" }, e.message));
        }
      };
      const submit = async () => {
        const newName = name.value.trim();
        const newFolder = folder.value.trim().replace(/^\/+|\/+$/g, "");
        if (!newName) {
          clear(status, h("p", { class: "error" }, "Enter a note name."));
          name.focus();
          return;
        }
        const args = { name: doc.name };
        if (newName !== doc.name) args.new_name = newName;
        if (newFolder !== here) args.new_folder = newFolder;
        if (!args.new_name && args.new_folder === void 0) {
          clear(status, h("p", { class: "error" }, "Nothing changed: give a new name or a different folder."));
          return;
        }
        clear(status, h("p", { class: "dim" }, "Moving\u2026"));
        try {
          const out = await this.api.tool("note_move", args);
          if (out.error) throw new Error(String(out.detail ?? out.error));
          const moved = String(out.path);
          const movedName = moved.split("/").pop().replace(/\.md$/, "");
          const updated = out.updated_links ?? [];
          this.recent = this.recent.filter((r) => r.path !== doc.path);
          this.showMenu(false);
          if (movedName !== doc.name) this.onMoved(doc.name, movedName);
          await this.open(moved);
          this.body.querySelector(sel("article.doc"))?.prepend(h(
            "div",
            { class: "note moved", role: "status" },
            `Moved from ${doc.path}. `,
            updated.length ? h(
              "details",
              {},
              h(
                "summary",
                {},
                `Updated links in ${updated.length} note${updated.length === 1 ? "" : "s"}.`
              ),
              h("ul", {}, updated.map((p) => h("li", {}, p)))
            ) : "No other note linked to it."
          ));
        } catch (e) {
          clear(status, h("p", { class: "error" }, e.message));
        }
      };
      const onEnter = (e) => {
        if (e.key === "Enter") void submit();
      };
      name.addEventListener("keydown", onEnter);
      folder.addEventListener("keydown", onEnter);
      clear(this.menu, h(
        "div",
        { class: "move-form" },
        h("h4", {}, "Rename or move"),
        h("label", { class: "f", for: "lib-mv-name" }, "Name"),
        name,
        h("label", { class: "f", for: "lib-mv-folder" }, "Folder"),
        folder,
        picker,
        h(
          "div",
          { class: "row2" },
          h("button", { class: "primary", type: "button", onclick: () => void submit() }, "Move"),
          h("button", { class: "ghost", type: "button", onclick: () => void this.paintMenu() }, "Cancel")
        ),
        status,
        h("p", { class: "note" }, "Every [[link]] to this note by its name is updated to match.")
      ));
      name.focus();
      name.select();
      void paintPicker();
    }
  };

  // src/folders.ts
  var purposes = [
    "own-current",
    "own-legacy",
    "own-docs",
    "research-docs",
    "third-party",
    "data",
    "logs/transcripts",
    "exclude"
  ];
  var folderFilter = "waiting";
  function formatFolderError(err) {
    const raw = err instanceof Error ? err.message : String(err ?? "Folder operation failed.");
    const stripped = raw.replace(/^(?:facts|capture|evidence):\s*/i, "").replace(/^(?:FOLDER_REFERENCE|GEOGRAPHER_UNAVAILABLE):\s*/i, "").trim();
    if (/\[WinError 2\]|FileNotFoundError|cannot find the path|no such file or directory/i.test(stripped)) {
      return "Folder not found. Check that the folder path exists on this computer.";
    }
    return stripped ? stripped[0].toUpperCase() + stripped.slice(1) : "Folder operation failed.";
  }
  async function folderReview(api, container, notice = "", onDecided = () => {
  }) {
    const out = await api.get(`/api/folders/page?status=${encodeURIComponent(folderFilter)}&limit=50`);
    const rerender = (message = "") => folderReview(api, container, message, onDecided);
    const status = h("p", { role: "status" }, notice);
    const filter = h("select", { "aria-label": "Which folders", onchange: () => {
      folderFilter = filter.value;
      void rerender();
    } }, h("option", { value: "waiting" }, "Waiting for a person"), h("option", { value: "accepted" }, "Accepted"));
    filter.value = folderFilter;
    const source = h("input", { type: "text", class: "folder-path-input", "aria-label": "Folder to survey", placeholder: "Full path to an attached source folder" });
    const scan = h("button", { type: "button", class: "ghost", disabled: !out.enabled, onclick: async () => {
      if (!source.value.trim()) {
        status.textContent = "Enter or paste a folder path first.";
        source.focus();
        return;
      }
      scan.disabled = true;
      status.textContent = "Surveying metadata\u2026";
      try {
        await api.post("/api/folders/survey", { path: source.value.trim() });
        await rerender();
      } catch (e) {
        status.textContent = formatFolderError(e);
      } finally {
        scan.disabled = false;
      }
    } }, "Survey folders");
    const cleanupStatus = h("p", { role: "status" }, "");
    const restoreId = h("input", { type: "text", "aria-label": "Cleanup journal", placeholder: "folder-prune journal name" });
    const applyCleanup = h("button", { type: "button", class: "ghost", disabled: true }, "Move previewed legacy cards");
    let cleanupFingerprint = "";
    const previewCleanup = h("button", { type: "button", class: "ghost", onclick: async () => {
      applyCleanup.disabled = true;
      cleanupFingerprint = "";
      try {
        const plan = await api.post("/api/folders/prune/preview", {});
        const unresolved = (plan.unqualified_ids ?? []).length;
        const malformed = Number(plan.buckets?.malformed ?? 0);
        cleanupStatus.textContent = `${plan.candidates} cards can move; ${unresolved} retained cards need structural review; ${malformed} cards are malformed.`;
        if (plan.qualification_complete && plan.candidates > 0) {
          cleanupFingerprint = plan.fingerprint;
          applyCleanup.disabled = false;
        }
      } catch (e) {
        cleanupStatus.textContent = formatFolderError(e);
      }
    } }, "Preview legacy cleanup");
    applyCleanup.onclick = async () => {
      applyCleanup.disabled = true;
      try {
        const result = await api.post("/api/folders/prune/apply", { fingerprint: cleanupFingerprint });
        restoreId.value = String(result.quarantine ?? "").split("/").pop() ?? "";
        cleanupStatus.textContent = `Moved ${result.removed} cards to reversible quarantine. Keep the journal name to restore them.`;
        cleanupFingerprint = "";
      } catch (e) {
        cleanupStatus.textContent = formatFolderError(e);
      }
    };
    const restoreCleanup = h("button", { type: "button", class: "ghost", onclick: async () => {
      if (!restoreId.value.trim()) {
        cleanupStatus.textContent = "Enter the cleanup journal name.";
        return;
      }
      try {
        const result = await api.post("/api/folders/prune/restore", { journal: restoreId.value.trim() });
        cleanupStatus.textContent = `Restored ${result.restored} cards.`;
        onDecided();
      } catch (e) {
        cleanupStatus.textContent = formatFolderError(e);
      }
    } }, "Restore cleanup");
    const refused = out.credential_refusals ?? { count: 0, paths: [] };
    const all = out.cards ?? [];
    const waitingCount = Number(out.counts?.waiting ?? 0);
    const selected = /* @__PURE__ */ new Set();
    const approveBatch = h("button", {
      type: "button",
      class: "ghost",
      disabled: true,
      title: "Select one or more waiting folder cards first",
      onclick: async () => {
        if (!selected.size) {
          status.textContent = "Select folder cards first.";
          return;
        }
        try {
          await api.post("/api/folders/approve-batch", { items: [...selected] });
          status.textContent = "Selected for the description batch: start it in Staging. Nothing is decided yet; each folder is still accepted on its own.";
        } catch (e) {
          status.textContent = formatFolderError(e);
        }
      }
    }, "Select for the description batch");
    const syncBatchButtons = () => {
      approveBatch.disabled = selected.size === 0;
    };
    const acceptPolicy = h("button", {
      type: "button",
      class: "ghost",
      disabled: !out.enabled || waitingCount === 0,
      title: !out.enabled ? "Folder policy acceptance is unavailable." : waitingCount === 0 ? "No waiting folder cards to accept." : "Library promotion mode must be agent. Sensitive, unchecked, data and log folders stay for you.",
      onclick: async () => {
        if (!source.value.trim()) {
          status.textContent = "Enter the surveyed folder first.";
          source.focus();
          return;
        }
        status.textContent = "Accepting unambiguous folders\u2026";
        try {
          const out2 = await api.post("/api/folders/accept-policy", { root: source.value.trim() });
          onDecided();
          await rerender(`Accepted ${out2.accepted.length} as suggested; ${out2.held.length} held for you.`);
        } catch (e) {
          status.textContent = formatFolderError(e);
        }
      }
    }, "Accept unambiguous folders");
    clear(
      container,
      h("h2", {}, "Folder purposes"),
      h("p", { class: "note" }, "Review suggested purpose and access before accepting. Attached sources remain read-only."),
      out.geo_enabled === false ? h("p", { class: "note" }, "Native folder review is available. Graph building requires a configured Geo-Grapher runtime.") : null,
      h("div", { class: "view-head" }, source, scan, approveBatch, acceptPolicy),
      h(
        "details",
        {},
        h("summary", {}, "Legacy card cleanup"),
        h("p", { class: "note" }, "Preview first. Cards are kept if their structural classification is not established."),
        previewCleanup,
        applyCleanup,
        restoreId,
        restoreCleanup,
        cleanupStatus
      ),
      h("div", { class: "folder-toolbar" }, filter, status),
      refused.count > 0 ? h(
        "details",
        {},
        h("summary", {}, `${refused.count} credential-like paths refused \u2014 names only`),
        h("ul", {}, refused.paths.map((path) => h("li", {}, path)))
      ) : h("p", { class: "dim" }, "No credential-like paths detected.")
    );
    const cards = h("div", { class: "folder-cards" });
    container.append(cards);
    const inheritedCards = h("div", { class: "folder-cards" });
    const inheritedDetails = h(
      "details",
      { class: "inherited-folders" },
      h("summary", {}, "Subfolders inherit their parent's suggestion \u2014 open to override"),
      inheritedCards
    );
    inheritedDetails.hidden = true;
    container.append(inheritedDetails);
    let visibleCount = 0;
    let nextCursor = String(out.next_cursor ?? "");
    const total = Number(folderFilter === "accepted" ? out.counts?.accepted : out.counts?.waiting);
    const pageStatus = h("p", { class: "dim", "aria-live": "polite" });
    const more = h("button", { type: "button", class: "ghost" }, "Show next 50 folders");
    const appendCard = (card) => {
      const accepted = card.status === "accepted";
      const cardPath = String(card.path ?? card.id ?? "");
      const article = h("article", { class: "folder-card", "aria-label": cardPath });
      const include = h("input", {
        type: "checkbox",
        "aria-label": `Select ${cardPath} for the description batch`,
        disabled: accepted || card.sensitivity?.sensitivity === "review_required",
        onchange: (event) => {
          if (event.target.checked) selected.add(card.id);
          else selected.delete(card.id);
          syncBatchButtons();
        }
      });
      const purpose = h("select", { "aria-label": "Purpose" }, purposes.map((p) => h("option", { value: p }, p)));
      purpose.value = card.decision?.purpose ?? card.suggested_purpose ?? "research-docs";
      const authorship = h(
        "select",
        { "aria-label": "Authorship" },
        h("option", { value: "" }, "Choose authorship"),
        ...["owner_created", "generated", "third_party"].map((value) => h("option", { value }, value))
      );
      const derived = {
        "own-current": "owner_created",
        "own-legacy": "owner_created",
        "own-docs": "owner_created",
        "research-docs": "third_party",
        "third-party": "third_party"
      };
      const updateAuthorship = () => {
        authorship.value = derived[purpose.value] ?? "";
        authorship.disabled = accepted || purpose.value === "exclude" || !!derived[purpose.value];
      };
      updateAuthorship();
      if (!derived[purpose.value] && card.decision?.authorship) authorship.value = card.decision.authorship;
      purpose.addEventListener("change", updateAuthorship);
      const graph = h("input", { type: "text", "aria-label": "Graph", maxlength: 120 });
      graph.value = card.decision?.graph ?? card.suggested_graph ?? "";
      const description = h("textarea", { class: "f", "aria-label": "Brief description", rows: 2, maxlength: 400 });
      description.value = card.decision?.description ?? card.description?.text ?? "";
      const outcome = h("p", { role: "status" }, card.state_label ?? (accepted ? "Decided and applied" : "Waiting for a decision"));
      const accept = h("button", { type: "button", class: "primary", disabled: accepted, onclick: async () => {
        accept.disabled = true;
        outcome.textContent = "Applying the reviewed decision\u2026";
        try {
          await api.post("/api/folders/accept", {
            id: card.id,
            folder_fingerprint: card.folder_fingerprint,
            purpose: purpose.value,
            graph: graph.value,
            description: description.value,
            authorship: authorship.value || null
          });
          onDecided();
          await rerender(`Accepted ${cardPath}. It now appears under Accepted.`);
        } catch (e) {
          outcome.textContent = formatFolderError(e);
          accept.disabled = false;
        }
      } }, "Accept folder decision");
      const draftStatus = h("p", { class: "note" }, accepted ? "Person-reviewed description" : card.description?.state === "model_draft" ? "Draft \u2014 not accepted" : "Awaiting a model draft \u2014 no model called");
      const approval = h("input", { type: "checkbox", "aria-label": "Approve one paid folder draft" });
      const draft = h("button", { type: "button", class: "ghost", disabled: accepted || !out.drafting_available, onclick: async () => {
        if (!approval.checked) {
          outcome.textContent = "Approve the bounded model call first.";
          return;
        }
        draft.disabled = true;
        try {
          const updated = await api.post("/api/folders/draft", { id: card.id, approve_spend: true });
          description.value = updated.description.text;
          draftStatus.textContent = "Draft \u2014 not accepted";
          outcome.textContent = "Draft staged for your review";
          approval.checked = false;
        } catch (e) {
          outcome.textContent = formatFolderError(e);
        } finally {
          draft.disabled = accepted || !out.drafting_available;
        }
      } }, "Draft from inventory metadata");
      article.append(
        h("h3", {}, cardPath),
        h("label", {}, include, " Select for the description batch"),
        h("p", { class: "dim" }, String(card.source_root ?? "")),
        h("p", { class: "note" }, "Inventory metadata observed; content not examined."),
        h("p", {}, `${Number(card.bytes ?? 0).toLocaleString()} bytes \xB7 ` + Object.entries(card.file_counts ?? {}).map(([kind, n]) => `${kind}: ${n}`).join(" \xB7 ")),
        h("p", { class: "note" }, Array.isArray(card.reasons) ? card.reasons.join("; ") : ""),
        h("label", {}, "Purpose ", purpose),
        h("label", {}, "Authorship ", authorship),
        h("label", {}, "Graph ", graph),
        draftStatus,
        ...card.queueable === true ? [h("button", {
          type: "button",
          class: "ghost",
          title: "Queue the documents of this reference folder for intake as Sources (no model call until processing)",
          onclick: async () => {
            try {
              const root = cardPath === "." ? card.source_root : `${card.source_root}/${cardPath}`;
              const out2 = await api.post("/api/folders/sources", { folder: root, limit: 200 });
              outcome.textContent = `Queued ${out2.queued} of ${out2.documents} documents as Sources; ${out2.remaining} remaining.`;
            } catch (e) {
              outcome.textContent = formatFolderError(e);
            }
          }
        }, "Queue documents as Sources")] : [],
        h("label", {}, "Brief description ", description),
        h(
          "details",
          {},
          h("summary", {}, "Optional model draft"),
          h("p", {}, out.drafting_available ? "Drafting is approved for this library ([folders] production_drafting). It checks inventory arithmetic and sensitivity; source text is never sent, and each draft is a paid Clerk call you approve below." : "Production drafting is disabled pending owner approval of a qualified Clerk. Drafting checks inventory arithmetic and sensitivity; source text is never sent."),
          h("label", {}, approval, " Approve one paid folder draft"),
          draft
        ),
        outcome,
        accept
      );
      if (card.inherited && card.status !== "accepted" && !card.decision) {
        inheritedDetails.hidden = false;
        inheritedCards.append(article);
      } else cards.append(article);
    };
    const appendPage = (items) => {
      for (const card of items) {
        appendCard(card);
        visibleCount++;
      }
      pageStatus.textContent = `Showing ${visibleCount} of ${total} folders.`;
      more.hidden = !nextCursor;
    };
    more.onclick = async () => {
      if (!nextCursor) return;
      more.disabled = true;
      try {
        const next = await api.get(`/api/folders/page?status=${encodeURIComponent(folderFilter)}&limit=50&cursor=${encodeURIComponent(nextCursor)}`);
        if (!container.isConnected) return;
        nextCursor = String(next.next_cursor ?? "");
        appendPage(next.cards ?? []);
      } catch (e) {
        if (String(e).includes("FOLDER_PAGE_STALE")) {
          await rerender("Folder cards changed; the list was refreshed.");
        } else status.textContent = formatFolderError(e);
      } finally {
        more.disabled = false;
      }
    };
    appendPage(all);
    container.append(pageStatus, more);
    if (!Number(out.counts?.total ?? 0)) container.append(h("p", { class: "dim" }, "No folder cards yet. Survey an attached content root to stage its suggestions."));
    else if (!total) container.append(h("p", { class: "dim" }, folderFilter === "waiting" ? `0 waiting. Nothing here. ${out.counts.accepted} accepted: choose Accepted to see them.` : "No accepted folders yet."));
  }

  // src/views.ts
  var BEST_FOR_TAGS = [
    "Talking_Fast",
    "Long_Conversations",
    "Small_Coding_Tasks",
    "Large_Coding_Tasks",
    "Long_Horizon_Tasks"
  ];
  var TIERS = ["Tier_1", "Tier_2", "Tier_3"];
  var untag = (s) => s.replace(/_/g, " ");
  var APPROVABLE = ["staged", "deferred", "failed", "partial"];
  var DEFERRABLE = ["staged", "approved", "enriched", "partial"];
  var Staging = class {
    // an offering to open once the list loads
    constructor(api, openNote, currentSession = () => "", onSessionUpdate = () => {
    }, openModels = () => {
    }, onBatch = () => {
    }, routeHint = () => "", libraryKey = () => "", findInSearch = () => {
    }, onWorkOpen = () => {
    }, onWorkAdd = () => {
    }) {
      this.api = api;
      this.openNote = openNote;
      this.currentSession = currentSession;
      this.onSessionUpdate = onSessionUpdate;
      this.openModels = openModels;
      this.onBatch = onBatch;
      this.routeHint = routeHint;
      this.libraryKey = libraryKey;
      this.findInSearch = findInSearch;
      this.onWorkOpen = onWorkOpen;
      this.onWorkAdd = onWorkAdd;
      this.el = h("div", { class: "view staging" });
      this.list = h("div", { class: "items", role: "listbox", "aria-label": "Staged items" });
      this.detail = h("div", { class: "detail" });
      this.folderHost = h("section", { class: "folder-host", "aria-label": "Folder purposes", hidden: true });
      this.kind = "source";
      this.status = "staged";
      // sources only: which part of their lifecycle
      this.selected = "";
      // Shown on every kind while approved sources wait, and while a
      // batch runs; polled only while one runs.
      this.banner = h("div", { class: "batch-banner", role: "status" });
      this.poll = 0;
      this.wasRunning = false;
      // True right after a decision's outcome message is shown, until the person
      // opens something else or explicitly refreshes: an automatic reload (the
      // SSE echo of this same decision, or someone else's) must not wipe it.
      this.detailLocked = false;
      // A person's Source draft, kept across an explicit reload after a stale-revision refusal.
      this.keptDrafts = /* @__PURE__ */ new Map();
      this.restoredLibrary = "";
      this.positionSavePending = false;
      this.resumeScroll = null;
      // Several sources decided at once: the person ticks the ones they mean, never an
      // "approve all", and never opening each in turn. Each ticked item is sent on its
      // own with the revision its row showed, so one that changed since is refused and
      // left untouched while the rest go through.
      this.picked = /* @__PURE__ */ new Set();
      this.rows = /* @__PURE__ */ new Map();
      this.bulkCount = h("span", { class: "dim" });
      this.bulkReason = h("input", {
        type: "text",
        placeholder: "Reason, to defer",
        "aria-label": "Reason for deferring the ticked items"
      });
      this.bulkApprove = h("button", { type: "button", class: "primary", onclick: () => void this.decideTicked("approve") });
      this.bulkDefer = h("button", { type: "button", class: "ghost", onclick: () => void this.decideTicked("defer") });
      this.bulkClear = h("button", { type: "button", class: "ghost", onclick: () => {
        this.picked.clear();
        this.list.querySelectorAll("input[type=checkbox]").forEach((box) => {
          box.checked = false;
        });
        this.paintBulk();
      } }, "Clear");
      this.bulkStatus = h("span", { role: "status" });
      this.bulk = h(
        "div",
        { class: "bulk-bar", role: "group", "aria-label": "Decide the ticked sources" },
        this.bulkCount,
        this.bulkApprove,
        this.bulkReason,
        this.bulkDefer,
        this.bulkClear,
        this.bulkStatus
      );
      this.bulkStatusFilter = "";
      this.hasTickableItems = false;
      this.listRequest = 0;
      this.countsRequest = 0;
      this.listLimit = 50;
      // how many rows the list asks for; "Show more" raises it
      this.paintKinds = () => {
      };
      this.evidenceMode = h("select", { "aria-label": "Review evidence layout" }, h("option", { value: "beside" }, "Evidence beside draft"), h("option", { value: "demand" }, "Evidence on demand"));
      this.stopped = false;
      this.pending = "";
      this.workBoard = new WorkBoard(this.api, this.onWorkAdd);
      this.workBoard.el.hidden = true;
      const heading = h("strong", {}, "Staging review");
      const intro = h("p", { class: "note" });
      const kinds = h("div", { class: "seg", role: "group", "aria-label": "Kind" });
      const statuses = h("select", { "aria-label": "Which sources", onchange: () => {
        this.status = statuses.value;
        this.selected = "";
        this.listLimit = 50;
        this.savePosition();
        void this.load(true);
      } }, [
        ["staged", "Captured, to review"],
        ["approved", "Approved, awaiting ingestion"],
        // Every status staging_list accepts is reachable (M1a): processing and accepted items
        // were in the library's counts but could not be listed here.
        ["processing", "Being ingested"],
        ["enriched", "Ingested, ready to accept"],
        ["partial", "Ingested with gaps"],
        ["queued", "Queued for capture"],
        ["failed", "Failed"],
        ["deferred", "Deferred"],
        ["accepted", "Accepted into the library"]
      ].map(([v, label]) => h("option", { value: v }, label)));
      this.statuses = statuses;
      this.el.addEventListener("scroll", () => this.savePosition(), { passive: true });
      const sourceWaiting = () => Object.entries(this.counts?.source ?? {}).filter(([status]) => ["queued", "staged", "approved", "partial", "enriched", "failed", "deferred"].includes(status)).reduce((n, [, count]) => n + count, 0);
      const paint = () => {
        heading.textContent = this.kind === "work" ? "Work tickets" : "Staging review";
        intro.textContent = this.kind === "work" ? "Plan, review and follow development and research work." : "Review captured material before adding it to this library.";
        const focusedKind = kinds.contains(document.activeElement) ? document.activeElement.dataset.kind : "";
        clear(kinds, [["source", "Sources"], ["folder", "Folders"], ["lens", "Lenses"], ["concept", "Concepts"], ["topic", "Topics"], ["offering", "Offerings"], ["import", "From V1"], ["work", "Work"]].map(([v, label]) => h("button", { "data-kind": v, "aria-label": v === "work" ? "Work" : void 0, "aria-pressed": String(this.kind === v), onclick: () => {
          this.selected = "";
          this.kind = v;
          if (v === "work") this.onWorkOpen();
          this.listLimit = 50;
          this.savePosition();
          paint();
          void this.load(true);
        } }, label, v === "work" ? null : h("span", { class: "queue-count", title: v === "source" ? "Sources across all waiting states; choose a filter below" : "Waiting for review" }, String(v === "offering" ? this.waitingOfferings ?? "\u2026" : this.counts ? v === "source" ? sourceWaiting() : this.counts[v]?.staged ?? 0 : "\u2026")))));
        if (focusedKind) kinds.querySelector(`[data-kind="${focusedKind}"]`)?.focus({ preventScroll: true });
        scan.style.display = this.kind === "concept" ? "" : "none";
        propose.style.display = this.kind === "topic" ? "" : "none";
        statuses.style.display = this.kind === "source" ? "" : "none";
        add.style.display = this.kind === "source" ? "" : "none";
        this.evidenceMode.style.display = ["folder", "work"].includes(this.kind) ? "none" : "";
        if (this.kind !== "source") {
          addForm.hidden = true;
          add.setAttribute("aria-expanded", "false");
        }
      };
      const propose = h("button", {
        class: "ghost",
        title: "Group the library's sources into topics, staged here for you to accept",
        onclick: async () => {
          clear(this.list, h("p", { class: "dim" }, "Asking the clerk to group the sources\u2026"));
          try {
            const out = await this.api.tool("topic_propose", {});
            if (out.error) throw new Error(String(out.detail ?? out.error));
            await this.load(true);
            const n = (out.proposed ?? []).length;
            this.list.prepend(h("p", { class: "note" }, out.detail ? String(out.detail) : `${n} topic${n === 1 ? "" : "s"} proposed from ${out.considered} sources.` + ((out.refile ?? []).length ? ` ${out.refile.length} source(s) fit a topic you already have.` : "")));
          } catch (e) {
            clear(this.list, h("p", { class: "error" }, e.message));
          }
        }
      }, "Propose topics");
      const scan = h("button", {
        class: "ghost",
        title: "Scan recorded term usages for a term seen across several sources",
        onclick: async () => {
          clear(this.list, h("p", { class: "dim" }, "Scanning term usages\u2026"));
          try {
            const out = await this.api.tool("concept_candidates", {});
            await this.load(true);
            const n = (out.staged ?? []).length;
            this.list.prepend(h("p", { class: "note" }, n ? `${n} new concept${n === 1 ? "" : "s"} staged.` : "Nothing new to stage."));
          } catch (e) {
            clear(this.list, h("p", { class: "error" }, e.message));
          }
        }
      }, "Scan for concepts");
      const addStatus = h("span", { role: "status", class: "dim" });
      const addRef = h("input", {
        type: "text",
        placeholder: "URL, arXiv id, DOI or GitHub repo",
        "aria-label": "Reference to add"
      });
      const addFile = document.createElement("input");
      addFile.type = "file";
      const ingest = async (ref, label) => {
        addStatus.textContent = `Adding ${label}\u2026`;
        try {
          const out = await this.api.tool("ingest", { ref });
          if (out.error) throw new Error(String(out.detail ?? out.refused ?? out.error));
          const failed = out.state === "failed" || out.status === "failed";
          const held = out.status === "already_held";
          addStatus.textContent = failed ? `Not added: ${out.reason ?? out.detail ?? "the fetch failed"} (Listed under Failed).` : held ? `Not added: ${out.name ?? label} is already held${out.path ? ` (${out.path})` : out.detail ? ` (${out.detail})` : ""}.` : `Staged ${out.name ?? label}.`;
          addRef.value = "";
          this.kind = "source";
          this.status = this.statuses.value = failed ? "failed" : "staged";
          paint();
          await this.load(true);
        } catch (e) {
          addStatus.textContent = `Not added: ${e.message}`;
        }
      };
      addFile.onchange = async () => {
        const file = addFile.files?.[0];
        addFile.value = "";
        if (!file) return;
        addStatus.textContent = `Uploading ${file.name}\u2026`;
        try {
          const saved = await this.api.attach(file);
          await ingest(saved.path, saved.name);
        } catch (e) {
          addStatus.textContent = `Not added: ${e.message}`;
        }
      };
      addRef.addEventListener("input", () => {
        if (addStatus.textContent) addStatus.textContent = "";
      });
      const addForm = h(
        "form",
        {
          class: "add-source",
          hidden: true,
          "aria-label": "Add a source",
          onsubmit: (e) => {
            e.preventDefault();
            const ref = addRef.value.trim();
            if (!ref) {
              addStatus.textContent = "Enter a URL, arXiv id, DOI, or GitHub repo first.";
              addRef.focus();
              return;
            }
            void ingest(ref, ref);
          }
        },
        addRef,
        h("button", { type: "submit", class: "primary" }, "Fetch and stage"),
        h("button", { type: "button", class: "ghost", onclick: () => addFile.click() }, "Choose a file\u2026"),
        addStatus
      );
      const add = h("button", {
        class: "ghost",
        title: "Add a source to Staging: a reference or a file",
        "aria-expanded": "false",
        onclick: () => {
          addForm.hidden = !addForm.hidden;
          add.setAttribute("aria-expanded", String(!addForm.hidden));
          if (!addForm.hidden) addRef.focus();
        }
      }, "Add source");
      paint();
      this.paintKinds = paint;
      this.evidenceMode.value = preference("evidence", "beside");
      const layout = () => this.el.classList.toggle("lib-evidence-demand", this.evidenceMode.value === "demand");
      layout();
      this.evidenceMode.onchange = () => {
        remember("evidence", this.evidenceMode.value);
        layout();
        const evidence = this.detail.querySelector("details.lib-review-evidence");
        if (evidence) evidence.open = this.evidenceMode.value === "beside";
      };
      this.splitEl = h("div", { class: "split" }, this.list, this.detail);
      this.el.append(
        h("div", { class: "view-head" }, heading, kinds),
        intro,
        h(
          "div",
          { class: "view-head review-toolbar" },
          statuses,
          this.evidenceMode,
          h("button", { class: "ghost", onclick: () => void this.load(true) }, "Refresh"),
          scan,
          propose,
          add
        ),
        addForm,
        this.banner,
        this.bulk,
        this.splitEl,
        this.folderHost,
        this.workBoard.el
      );
      this.bulk.hidden = true;
    }
    workChanged() {
      if (this.kind === "work") this.workBoard.workChanged();
    }
    savePosition() {
      if (this.resumeScroll !== null) return;
      if (!this.restoredLibrary) {
        this.positionSavePending = true;
        return;
      }
      this.writePosition();
    }
    writePosition() {
      if (!this.restoredLibrary || this.resumeScroll !== null) return;
      try {
        sessionStorage.setItem("librarian.queue." + this.restoredLibrary, JSON.stringify({
          kind: this.kind,
          status: this.status,
          selected: this.selected,
          scroll: this.el.scrollTop
        }));
        this.positionSavePending = false;
      } catch {
      }
    }
    restorePosition() {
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
        if (!saved || !["source", "lens", "concept", "topic", "offering", "import", "folder", "work"].includes(saved.kind) || !Array.from(this.statuses.options).some((option) => option.value === saved.status)) return;
        this.kind = saved.kind;
        this.statuses.value = this.status = saved.status;
        this.selected = String(saved.selected ?? "");
        this.resumeScroll = Number(saved.scroll) || 0;
        this.paintKinds();
      } catch {
      }
    }
    syncLibraryState() {
      this.restorePosition();
    }
    async finishRestore(ids) {
      if (this.resumeScroll === null) return;
      const scroll = this.resumeScroll;
      if (this.selected && ids.includes(this.selected)) {
        if (this.kind === "offering") await this.showOffering(this.selected);
        else await this.show(this.selected);
      } else if (this.selected && this.kind !== "offering" && this.kind !== "folder") {
        const moved = this.selected;
        this.resumeScroll = null;
        try {
          const item = await this.api.tool("staging_show", { item_id: moved });
          const status = String(item?.status ?? item?.item?.status ?? "");
          if (!item?.error && status) {
            await this.focusItem(this.kind, moved, status);
            this.detail.prepend(h(
              "p",
              { class: "note", role: "status" },
              `The card you had open moved to "${status}" while you were away; showing it there.`
            ));
            return;
          }
        } catch {
        }
        this.selected = "";
      } else this.selected = "";
      this.resumeScroll = null;
      this.el.scrollTop = scroll;
    }
    dispose() {
      this.workBoard.dispose();
      this.stopped = true;
      window.clearTimeout(this.poll);
    }
    /** Authorship is a label, never a gate: a file is third_party unless a person says it is theirs. Setting
     *  it moves the label, the paper's graph and its link; the original is never edited (Track G4). */
    labelControl(item) {
      if (!item.id || !String(item.file ?? "").toLowerCase().endsWith(".pdf")) return null;
      const label = h(
        "select",
        { "aria-label": "Authorship label" },
        h("option", { value: "third_party" }, "Someone else's (third party)"),
        h("option", { value: "owner_created" }, "Mine (owner created)")
      );
      const status = h("span", { role: "status", class: "note" });
      const apply = h("button", { type: "button", class: "ghost", onclick: async () => {
        apply.disabled = true;
        status.textContent = "Changing the label\u2026";
        try {
          const out = await this.api.post("/api/sources/label", { id: item.id, label: label.value });
          status.textContent = out.unchanged ? "Already labelled so." : `Labelled ${out.label}; the paper ${out.published === "complete" ? "now sits in the matching graph" : "was not republished (" + (out.published ?? "no Geo-Grapher") + ")"}.`;
        } catch (e) {
          status.textContent = e.message;
        } finally {
          apply.disabled = false;
        }
      } }, "Set label");
      return h("p", { class: "note" }, "Who made this file? ", label, " ", apply, " ", status);
    }
    /** The bar over the list: how many are ticked, and what can be done with them. */
    paintBulk() {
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
    async decideTicked(decision) {
      const ids = [...this.picked].filter((id) => this.rows.has(id));
      if (!ids.length) return;
      const reason = this.bulkReason.value.trim();
      if (decision === "defer" && !reason) {
        this.bulkStatus.textContent = "A deferral needs its reason.";
        this.bulkReason.focus();
        return;
      }
      for (const button of [this.bulkApprove, this.bulkDefer, this.bulkClear]) button.disabled = true;
      this.bulkStatus.textContent = `Sending ${ids.length}\u2026`;
      const done = [], changed = [], refused = [];
      for (const id of ids) {
        const row = this.rows.get(id) ?? {};
        const name = String(row.name || id);
        try {
          const out = await this.api.tool("staging_decide", {
            item_ids: [id],
            decision,
            ...decision === "defer" ? { reason } : {},
            ...row.staged_revision ? { staged_revision: row.staged_revision } : {}
          });
          const r = (out.results ?? [])[0] ?? out;
          if (out.refused === "DOCUMENT_ACTIVE") changed.push(name);
          else if (out.error || r.error || r.refused) {
            refused.push(`${name}: ${String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error)}`);
          } else done.push(name);
        } catch (e) {
          refused.push(`${name}: ${e.message}`);
        }
        this.picked.delete(id);
      }
      this.bulkStatus.textContent = "";
      if (decision === "defer" && !changed.length && !refused.length) this.bulkReason.value = "";
      await this.load();
      this.detailLocked = true;
      const verb = decision === "approve" ? "Approved" : "Deferred";
      clear(this.detail, h(
        "div",
        { class: "bulk-outcome", role: "status" },
        h("p", { class: done.length ? "ok" : "dim" }, `${verb} ${done.length} of ${ids.length}.` + (decision === "approve" && done.length ? " They wait for the batch above: nothing is in the library yet." : "")),
        done.length ? h("ul", {}, done.map((name) => h("li", {}, name))) : null,
        changed.length ? h("p", { class: "warn" }, `Changed since this list was shown, so left untouched: ${changed.join(", ")}. Open each to see what changed before deciding it.`) : null,
        refused.length ? h("p", { class: "error" }, "Not decided:") : null,
        refused.length ? h("ul", {}, refused.map((text) => h("li", {}, text))) : null
      ));
    }
    /** `reset`: an explicit visit (opening the view, Refresh, switching kind) —
     * always shows the placeholder when nothing is selected. Left false, an
     * automatic reload (another surface's decision arriving over the event
     * stream) refreshes the list without wiping a just-shown outcome message. */
    async load(reset = false) {
      this.restorePosition();
      this.workBoard.el.hidden = this.kind !== "work";
      this.el.querySelector(".lib-review-toolbar").hidden = this.kind === "work";
      this.banner.hidden = this.kind === "work";
      if (this.kind === "work") {
        ++this.listRequest;
        this.splitEl.hidden = true;
        this.folderHost.hidden = true;
        this.bulk.hidden = true;
        await this.workBoard.load();
        return;
      }
      this.workBoard.dispose();
      const request = ++this.listRequest;
      if (reset) this.detailLocked = false;
      clear(this.list, h("p", { class: "dim" }, "Loading\u2026"));
      this.bulkStatusFilter = this.kind === "source" ? this.status : "";
      this.hasTickableItems = false;
      this.paintBulk();
      if (this.kind === "folder") {
        clear(this.detail);
        this.splitEl.hidden = true;
        this.folderHost.hidden = false;
        const folderHost = h("div");
        const refreshCounts = () => {
          const countRequest = ++this.countsRequest;
          void this.api.tool("staging_list", { kind: "", status: "staged", limit: 1 }).then((counted) => {
            if (!this.stopped && counted.counts && countRequest === this.countsRequest) {
              this.counts = counted.counts;
              this.paintKinds();
            }
          }).catch(() => {
          });
        };
        try {
          await folderReview(this.api, folderHost, "", refreshCounts);
          if (request === this.listRequest && this.kind === "folder" && !this.stopped) clear(this.folderHost, folderHost);
        } catch (e) {
          if (request === this.listRequest) clear(this.folderHost, h("p", { class: "error" }, e.message));
        }
        return;
      }
      this.folderHost.hidden = true;
      this.splitEl.hidden = false;
      if (this.kind === "offering") return this.loadOfferings(request);
      try {
        const status = this.kind === "source" ? this.status : "staged";
        const countRequest = ++this.countsRequest;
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
        if (this.waitingOfferings === void 0 || reset) {
          void this.api.get("/api/offerings/staged").then((data) => {
            if (request !== this.listRequest || this.stopped || !Array.isArray(data.offerings)) return;
            this.waitingOfferings = data.offerings.filter((row2) => row2.status !== "declined").length;
            this.paintKinds();
          }).catch(() => {
          });
        }
        const items = out.items ?? [];
        const total = Number(out.total ?? items.length);
        const canTick = (item) => !(item.ref && (item.status === "queued" || item.status === "failed"));
        this.rows = new Map(items.map((item) => [String(item.id), item]));
        this.bulkStatusFilter = status;
        this.hasTickableItems = items.some(canTick);
        for (const id of [...this.picked]) {
          const rowItem = this.rows.get(id);
          if (!rowItem || !canTick(rowItem)) this.picked.delete(id);
        }
        const ticking = this.kind === "source" && this.hasTickableItems && (APPROVABLE.includes(status) || DEFERRABLE.includes(status));
        this.list.setAttribute("role", ticking ? "list" : "listbox");
        const row = (item, button) => ticking && canTick(item) ? h(
          "div",
          { class: "item-row", role: "listitem" },
          h("input", {
            type: "checkbox",
            "data-tick": item.id,
            checked: this.picked.has(String(item.id)),
            "aria-label": `Tick ${item.name || item.id}`,
            onchange: (event) => {
              const box = event.target;
              if (box.checked) this.picked.add(String(item.id));
              else this.picked.delete(String(item.id));
              this.bulkStatus.textContent = "";
              this.paintBulk();
            }
          }),
          button
        ) : button;
        this.paintBulk();
        clear(
          this.list,
          h("p", { class: "dim" }, `${out.total ?? items.length} ${status === "staged" ? "waiting" : status}`),
          items.length ? items.map((item) => row(item, h(
            "button",
            {
              "data-item": item.id,
              class: `item${item.id === this.selected ? " sel" : ""}`,
              ...ticking ? { "aria-current": item.id === this.selected ? "true" : void 0 } : { role: "option", "aria-selected": String(item.id === this.selected) },
              onclick: () => this.show(item.id)
            },
            item.sensitivity === "review" ? h("span", { class: "flag", title: "sensitive: a person decides" }, "\u2691 ") : null,
            item.name || item.id,
            h("small", {}, (item.kind === "lens" ? [item.source ? `from ${item.source}` : "", item.locator] : item.kind === "concept" ? [`${item.sources ?? 0} source${item.sources === 1 ? "" : "s"}`, `${item.usages ?? 0} usage${item.usages === 1 ? "" : "s"}`] : item.kind === "topic" ? [`${item.coverage?.sources ?? 0} of ${item.coverage?.of ?? 0} sources`, item.duplicate_of ? `close to ${item.duplicate_of}` : ""] : item.ref ? [item.failure ? `failed: ${item.failure.stage}` : "not yet fetched", item.note] : item.status === "enriched" || item.status === "partial" ? [item.topic, `coverage ${item.processing?.coverage ?? "?"}`] : item.status === "failed" ? [`failed at ${item.failure?.stage ?? "?"}`] : [
              item.topic,
              item.drafted ? "drafted" : item.reviewed ? "draft queued" : "no draft yet",
              item.deep_read ? `read ${item.deep_read}` : "",
              item.fit
            ]).filter(Boolean).join(" \xB7 "))
          ))) : h("p", { class: "dim" }, "Nothing here."),
          // The list is a page: say so, and let the rest be reached (the header counts them all).
          total > items.length ? h(
            "p",
            { class: "note" },
            `Showing ${items.length} of ${total}. `,
            h(
              "button",
              { class: "ghost", type: "button", onclick: () => {
                this.listLimit += 50;
                void this.load();
              } },
              "Show 50 more"
            )
          ) : null
        );
        await this.finishRestore(items.map((item) => item.id));
        if (!this.selected && !this.detailLocked) {
          const emptyHint = {
            concept: "No staged concepts yet. Use \u201CScan for concepts\u201D above to look for recurring terms across sources.",
            topic: "No proposed topics yet. Use \u201CPropose topics\u201D above to group the library's sources.",
            lens: "No lenses waiting for review. Deep-read a source to stage candidate lenses.",
            import: "No V1 notes waiting for review.",
            source: "No sources match this filter. Choose another filter above or click \u201CAdd source\u201D."
          };
          clear(this.detail, h(
            "p",
            { class: "dim" },
            items.length ? "Choose an item to see its draft beside its evidence." : emptyHint[this.kind] ?? "Nothing waiting here right now."
          ));
        }
      } catch (e) {
        clear(this.list, h("p", { class: "error" }, e.message));
      }
      void this.paintBanner();
    }
    /** Open one staged offering here (the chat's "Read the draft" on a promotion question). */
    focusOffering(id) {
      this.kind = "offering";
      this.selected = id;
      this.pending = id;
      this.paintKinds();
    }
    /** Jump directly to a staged item from Search -> staging scope. */
    async focusItem(kind, id, status = "") {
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
    async loadOfferings(request) {
      try {
        const out = await this.api.get("/api/offerings/staged");
        if (request !== this.listRequest || this.stopped) return;
        const rows = out.offerings ?? [];
        const waiting = rows.filter((r) => r.status !== "declined").length;
        this.waitingOfferings = waiting;
        this.paintKinds();
        clear(
          this.list,
          h("p", { class: "dim" }, `${waiting} waiting${rows.length > waiting ? ` \xB7 ${rows.length - waiting} declined` : ""}`),
          rows.length ? rows.map((r) => h(
            "button",
            {
              "data-item": r.offering,
              class: `item${r.offering === this.selected ? " sel" : ""}`,
              role: "option",
              "aria-selected": String(r.offering === this.selected),
              onclick: () => void this.showOffering(r.offering)
            },
            r.challenged ? h("span", { class: "flag", title: "a claim the review challenged was kept: yours to weigh" }, "\u2691 ") : null,
            r.title,
            h("small", {}, [
              r.project || "Insights",
              `${r.claims} claim${r.claims === 1 ? "" : "s"}`,
              r.question ? "asked: promote?" : r.status === "declined" ? "declined" : "",
              r.session_status === "closed" ? "session closed" : ""
            ].filter(Boolean).join(" \xB7 "))
          )) : h("p", { class: "dim" }, "No offering waits to be promoted.")
        );
        await this.finishRestore(rows.map((row) => row.offering));
        if (this.pending) {
          const id = this.pending;
          this.pending = "";
          return this.showOffering(id);
        }
        if (!this.selected && !this.detailLocked) {
          clear(this.detail, h(
            "p",
            { class: "dim" },
            rows.length ? "Choose an offering to read it before deciding." : "No offerings waiting right now."
          ));
        }
      } catch (e) {
        clear(this.list, h("p", { class: "error" }, e.message));
      }
      void this.paintBanner();
    }
    async showOffering(id) {
      this.selected = id;
      this.savePosition();
      this.detailLocked = false;
      this.list.querySelectorAll(sel(".item")).forEach((button) => {
        const selected = button.dataset.item === id;
        button.classList.toggle(cls("sel"), selected);
        if (button.getAttribute("role") === "option") button.setAttribute("aria-selected", String(selected));
        else if (selected) button.setAttribute("aria-current", "true");
        else button.removeAttribute("aria-current");
      });
      clear(this.detail, h("p", { class: "dim" }, "Loading\u2026"));
      let r;
      try {
        r = await this.api.get(`/api/offerings/staged?id=${encodeURIComponent(id)}`);
      } catch (e) {
        clear(this.detail, h("p", { class: "error" }, e.message));
        return;
      }
      if (this.selected !== id || this.stopped) return;
      const status = h("div", { role: "status" });
      const decide = (d) => async () => {
        try {
          const out = await this.api.post("/api/offerings/decide", { id, decision: d });
          if (out.error) throw new Error(String(out.detail ?? out.error));
          this.selected = "";
          await this.load();
          this.detailLocked = true;
          clear(this.detail, h(
            "p",
            { class: "ok", role: "status" },
            out.resumed ? `${r.title}: answered - the session carries on and ${d === "promote" ? "promotes" : "declines"} it.` : out.promoted ? [`${r.title}: promoted to `, h("a", { href: "#", onclick: (e) => {
              e.preventDefault();
              this.openNote(String(out.promoted));
            } }, String(out.promoted)), out.findable === false ? " (not yet found by search)" : "", "."] : `${r.title}: declined. It stays here, and can still be promoted.`
          ));
        } catch (e) {
          clear(status, h("p", { class: "error" }, e.message));
        }
      };
      const review = r.review ?? {};
      const reviewed = ["holds", "unchecked", "queued"].filter((k) => review[k]).map((k) => `${review[k]} ${k}`);
      clear(
        this.detail,
        h("div", { class: "view-head" }, h("strong", {}, r.title)),
        h("p", { class: "dim" }, [
          r.kind.replace(/_/g, " "),
          r.created,
          `for ${r.project || "Insights"}`,
          `${r.claims} claim${r.claims === 1 ? "" : "s"}, each quote found in its source`,
          reviewed.length ? `review: ${reviewed.join(", ")}${review.by ? ` (${review.by})` : ""}` : "",
          `session ${r.session} (${r.session_status})`
        ].filter(Boolean).join(" \xB7 ")),
        r.challenged ? h("p", { class: "warn" }, `\u2691 ${r.challenged} claim${r.challenged === 1 ? "" : "s"} the review challenged ${r.challenged === 1 ? "was" : "were"} kept by the agent, with its reason - read ${r.challenged === 1 ? "it" : "them"} before promoting.`) : null,
        h("p", { class: "note" }, r.question ? "The session has asked you to promote this. Your choice here answers it." : r.status === "declined" ? "You declined this. It stays in staging; promoting it now still moves it into the library." : "The session has not asked yet. Promoting moves it into the library now."),
        h("div", { class: "offering-body" }, render(String(r.text ?? ""), this.openNote, { frontmatter: true })),
        h(
          "div",
          { class: "row2 tight" },
          h("button", { class: "primary", onclick: decide("promote") }, "Promote into the library"),
          r.status === "declined" ? null : h("button", { class: "ghost", onclick: decide("decline") }, "Decline")
        ),
        status
      );
    }
    /** Approving a source only queues it: a person begins the batch here, and nothing
     * else starts it. The count is the approved set not yet
     * started; while a batch runs, later approvals are counted apart, for the next run. */
    async focusBatch(id) {
      await this.paintBanner();
      const button = this.banner.querySelector(`[data-command="${id}"]`);
      if (button) {
        button.focus();
        return;
      }
      this.banner.append(h("p", { class: "note" }, "This batch action is unavailable for the current queue."));
    }
    async paintBanner() {
      let b;
      try {
        b = await this.api.tool("batch_status", {});
      } catch {
        clear(this.banner);
        return;
      }
      if (this.stopped) return;
      const waiting = Number(b.waiting ?? 0);
      const running = b.status === "running";
      const start = (id, label, args, cls2 = "primary") => h("button", { class: cls2, "data-command": id, onclick: async (e) => {
        const button = e.currentTarget;
        button.disabled = true;
        try {
          const out = await this.api.tool("process_approved", { ...args, background: true });
          if (out.error || out.refused) throw new Error(String(out.detail ?? out.refused ?? out.error));
        } catch (err) {
          this.banner.append(h("p", { class: "error" }, err.message));
          button.disabled = false;
          return;
        }
        this.onBatch("start");
        void this.paintBanner();
      } }, label);
      const rows = [];
      if (running) {
        const cur = b.current ?? {};
        rows.push(h(
          "div",
          { class: "row2 tight" },
          h(
            "span",
            {},
            h("strong", {}, `Processing ${b.processed ?? 0} of ${b.total ?? 0}`),
            cur.item ? ` \xB7 ${cur.item}: ${cur.stage}${cur.detail ? ` - ${cur.detail}` : ""}` : ""
          ),
          h("button", { class: "ghost", "data-command": "stop", onclick: async (e) => {
            const button = e.currentTarget;
            button.disabled = true;
            try {
              const result = await this.api.tool("batch_cancel", {});
              if (result.error || result.refused) throw Error(String(result.detail ?? result.error ?? result.refused));
              await this.paintBanner();
            } catch (err) {
              button.disabled = false;
              this.banner.append(h("p", { class: "error" }, err.message));
            }
          } }, "Stop after this stage")
        ));
        if (waiting) rows.push(h("p", { class: "note inline" }, `${waiting} more approved, waiting for the next run.`));
      } else {
        const unfinished = (b.items ?? []).some((i) => i.status === "processing");
        if (b.status === "failed") {
          rows.push(h(
            "p",
            { class: "error" },
            `Batch processing stopped: ${b.detail ?? "review the unfinished source before resuming"}.`
          ));
        }
        if (unfinished && ["interrupted", "cancelled", "failed"].includes(b.status)) {
          rows.push(h(
            "div",
            { class: "row2 tight" },
            h("span", {}, `The last batch stopped${b.detail ? ` (${b.detail})` : ""} with sources unfinished.`),
            start("resume", "Resume it", { resume: b.run }, "ghost")
          ));
        }
        if (waiting) {
          rows.push(h(
            "div",
            { class: "row2 tight" },
            h("strong", {}, waiting === 1 ? "1 source approved and awaiting ingestion." : `${waiting} sources approved and awaiting ingestion.`),
            start("approved", "Process approved sources", {})
          ));
        }
        const onModel = Number(b.waiting_on_model ?? 0);
        if (onModel) {
          rows.push(h(
            "div",
            { class: "row2 tight" },
            h(
              "span",
              {},
              `${onModel} source${onModel === 1 ? " has" : "s have"} reading steps that waited for a model. With models chosen (`,
              h("button", { class: "link", type: "button", onclick: () => this.openModels() }, "Choose models"),
              "), run just those steps:"
            ),
            start("retry", "Run the waiting steps", { retry_waiting: true }, "ghost")
          ));
        }
      }
      if (rows.length && !running) rows.push(h("small", { class: "note" }, this.routeHint() + " Estimated cost and total content sent are unknown before the run."));
      if (this.wasRunning && !running && b.status === "finished") this.onBatch("finish");
      clear(this.banner, rows.length ? h("div", { class: "warn" }, rows) : null);
      window.clearTimeout(this.poll);
      if (running) this.poll = window.setTimeout(() => void this.paintBanner(), 2e3);
      else if (this.wasRunning && this.kind === "source") void this.load();
      this.wasRunning = running;
    }
    decisionError(status, id, error, keep) {
      clear(
        status,
        h("p", { class: "error" }, error.message),
        h("button", { class: "ghost", onclick: () => {
          if (keep) this.keptDrafts.set(id, keep());
          void this.show(id);
        } }, keep ? "Reload item, keeping your edits" : "Reload item (discards form edits)")
      );
    }
    async show(id) {
      this.selected = id;
      this.savePosition();
      this.detailLocked = false;
      this.list.querySelectorAll(sel(".item")).forEach((button) => {
        const selected = button.dataset.item === id;
        button.classList.toggle(cls("sel"), selected);
        if (button.getAttribute("role") === "option") button.setAttribute("aria-selected", String(selected));
        else if (selected) button.setAttribute("aria-current", "true");
        else button.removeAttribute("aria-current");
      });
      clear(this.detail, h("p", { class: "dim" }, "Loading\u2026"));
      let item;
      try {
        item = await this.api.tool("staging_show", { item_id: id });
        if (item.error) throw new Error(String(item.detail ?? item.error));
      } catch (e) {
        clear(this.detail, h("p", { class: "error" }, e.message));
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
      const bottom = h("textarea", { class: "f", id: "lib-bl", placeholder: "One or two sentences: what this is, from the evidence." });
      bottom.value = draft.bottom_line ?? "";
      const solves = h("textarea", { class: "f short", id: "lib-solves", placeholder: "What problem it solves, for whom." });
      solves.value = draft.what_it_solves ?? "";
      const reason = h("input", { type: "text", placeholder: "Reason (for a rejection or deferral)", "aria-label": "Reason" });
      const status = h("div", { role: "status" });
      const kept = this.keptDrafts.get(id);
      if (kept) {
        this.keptDrafts.delete(id);
        bottom.value = kept.bottom_line;
        solves.value = kept.what_it_solves;
        reason.value = kept.reason;
        status.append(h(
          "p",
          { class: "note" },
          "Your edits were kept over the reloaded item. Check them against what changed, then decide again."
        ));
      }
      const keep = () => ({ bottom_line: bottom.value, what_it_solves: solves.value, reason: reason.value });
      const isModel = item.source_kind === "model";
      const bestFor = new Set(item.fields?.best_for ?? []);
      let suggestedTier = item.fields?.suggested_tier ?? "";
      const bestForButtons = BEST_FOR_TAGS.map((tag) => {
        const btn2 = h("button", {
          type: "button",
          "aria-pressed": String(bestFor.has(tag)),
          onclick: () => {
            if (bestFor.has(tag)) bestFor.delete(tag);
            else bestFor.add(tag);
            btn2.setAttribute("aria-pressed", String(bestFor.has(tag)));
          }
        }, untag(tag));
        return btn2;
      });
      const tierButtons = TIERS.map((t) => h("button", {
        type: "button",
        "aria-pressed": String(suggestedTier === t),
        onclick: () => {
          suggestedTier = t;
          tierButtons.forEach((b, i) => b.setAttribute("aria-pressed", String(TIERS[i] === t)));
        }
      }, untag(t)));
      const decide = (decision) => async () => {
        try {
          const out = await this.api.tool("staging_decide", {
            item_ids: [id],
            decision,
            reason: reason.value,
            ...item.revision ? { revision: item.revision } : {},
            ...item.staged_revision ? { staged_revision: item.staged_revision } : {},
            bottom_line: bottom.value,
            what_it_solves: solves.value,
            ...isModel ? { fields: {
              ...!item.promotion_progress || item.fields?.best_for !== void 0 || bestFor.size ? { best_for: Array.from(bestFor) } : {},
              ...suggestedTier ? { suggested_tier: suggestedTier } : {}
            } } : {}
          });
          const r = (out.results ?? [])[0] ?? out;
          if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error));
          const outcome = decision === "accept" ? (r.merged_into ? `Merged ${(r.sections ?? []).join(", ") || "its sections"} into ${r.merged_into}; the previous text is kept on this item.` : r.promotion && !r.promotion.catalogued ? `Accepted: ${r.promotion.status}.` : `Accepted into the library and catalogued (coverage: ${r.coverage ?? "unknown"}).`) + (r.handoff ? " It joins your session as an undecided candidate." : "") + (r.originals_retained?.length ? " Attachments were copied; originals remain in place." : "") + (r.handoff_warning ? " Session handoff was not recorded; the library decision remains saved. Review the original session." : "") : decision === "approve" ? "Approved for ingestion: it waits for the batch above. Nothing is in the library yet." : decision === "reject" ? "Rejected." : "Deferred.";
          this.selected = "";
          if (r.session && r.session.session === this.currentSession()) this.onSessionUpdate(r.session);
          await this.load();
          this.detailLocked = true;
          clear(
            this.detail,
            h("p", { class: "ok", role: "status" }, `${item.name}: ${outcome}`),
            (r.embedding_warnings ?? []).map((w) => h("p", { class: "warn" }, `Derived embeddings \xB7 ${w.stage}: ${w.error}. ${w.next}`))
          );
        } catch (e) {
          this.decisionError(status, id, e, keep);
        }
      };
      const draftIt = async () => {
        clear(status, h("p", { class: "dim" }, "Asking the clerk for an unframed draft\u2026"));
        try {
          const out = await this.api.tool("staging_review", { item_id: id });
          if (out.error) throw new Error(String(out.detail ?? out.error));
          await this.show(id);
          if (out.draft?.status === "queued") {
            const why = out.draft.reason ? String(out.draft.reason) : "no clerk model is available";
            this.detail.prepend(h(
              "p",
              { class: "warn", role: "status" },
              `Queued: the clerk could not run (${why}). ` + (why.includes("experimental") ? "You're using an experimental clerk route - this reminder will disappear once qualified. " : "Choose or qualify a Small tasks model in Settings \u2192 Models & services, or run the clerk agent. "),
              h("button", { class: "ghost", onclick: () => this.openModels() }, "Qualify clerk now")
            ));
          }
        } catch (e) {
          clear(status, h("p", { class: "error" }, e.message));
        }
      };
      const readIt = async () => {
        clear(status, h("p", { class: "dim" }, "Reading the whole text, part by part\u2026"));
        try {
          const out = await this.api.tool("deep_read", { item_id: id });
          if (out.error) throw new Error(String(out.detail ?? out.error));
          await this.show(id);
          const lensNote = out.lenses_staged?.length ? ` ${out.lenses_staged.length} lens${out.lenses_staged.length === 1 ? "" : "es"} staged for review under Lenses.` : "";
          const waitNote = out.waiting_on_clerk ? ` ${out.waiting_on_clerk} part${out.waiting_on_clerk === 1 ? "" : "s"} waiting on a clerk model.` : "";
          this.detail.querySelector("[role=status]")?.replaceChildren(h(
            "p",
            { class: "ok" },
            `Read ${out.read} of ${out.chunks} parts.${lensNote}${waitNote}`
          ));
          void this.load();
        } catch (e) {
          clear(status, h("p", { class: "error" }, e.message));
        }
      };
      const dr = item.deep_read;
      const readCount = dr ? Object.keys(dr.read ?? {}).length : 0;
      const readLine = !dr ? "Only the opening of this source has been read." : dr.version !== 2 ? "Deep read: earlier progress recorded only how many parts were read, not which text, so it is stale. Deep read again to read the text as it is now." : `Deep read: ${readCount} of ${dr.chunks} parts read${dr.lenses?.length ? `, ${dr.lenses.length} lens${dr.lenses.length === 1 ? "" : "es"} staged` : ""}.`;
      const sections = Object.entries(item.sections ?? {}).filter(([, t]) => t);
      const queued = item.review?.queued ?? [];
      const missing = item.readiness ?? [];
      const st = String(item.status ?? "staged");
      const btn = (label, d, cls2 = "ghost", title = "") => h("button", { class: cls2, onclick: decide(d), ...title ? { title } : {} }, label);
      const proc = item.processing ?? {};
      const interrupted = item.promotion_progress && !item.promotion_progress.completed_at;
      const buttons = st === "accepted" ? [
        h("button", { class: "primary", onclick: () => this.openNote(item.accepted_to) }, "Open in Obsidian"),
        h("button", { class: "ghost", onclick: () => this.findInSearch(String(item.name ?? "")) }, "Find in Search")
      ] : interrupted ? [btn("Finish acceptance", "accept", "primary"), btn("Reject", "reject"), btn("Defer", "defer")] : item.revision_of ? [btn("Accept", "accept", "primary"), btn("Reject", "reject"), btn("Defer", "defer")] : st === "enriched" ? [btn("Accept into library", "accept", "primary"), btn("Reject", "reject"), btn("Defer", "defer")] : st === "partial" ? [
        btn("Approve for ingestion again", "approve", "primary", "Runs only the unfinished stages; finished ones are kept"),
        btn("Accept with partial coverage", "accept", "ghost", "The note records its coverage and what was not examined"),
        btn("Reject", "reject"),
        btn("Defer", "defer")
      ] : st === "approved" ? [btn("Reject", "reject"), btn("Defer", "defer", "ghost", "Take it out of the waiting batch")] : st === "processing" || st === "queued" ? [] : st === "failed" ? [btn("Approve for ingestion again", "approve", "primary"), btn("Reject", "reject")] : st === "staged" || st === "deferred" ? [
        btn("Approve for ingestion", "approve", "primary", "Read it in full and review it in the next batch, then accept it"),
        btn("Reject", "reject"),
        btn("Defer", "defer"),
        btn("Accept as captured", "accept", "ghost", "Catalogue it now from what capture read, without ingesting it; the note records coverage: captured")
      ] : [];
      const stage = st === "accepted" ? h("p", { class: "note" }, `Accepted into the library (coverage: ${item.coverage ?? proc.coverage ?? "unknown"}).`) : st === "approved" ? h("p", { class: "note" }, "Approved for ingestion: it waits for the batch (the banner above). Nothing is in the library yet.") : st === "processing" ? h("p", { class: "note" }, `Being ingested in ${item.batch ?? "a batch"}.`) : st === "enriched" || st === "partial" ? h(
        "div",
        {},
        h("p", { class: "note" }, st === "enriched" ? `Ingested in ${proc.run ?? "a batch"}: every stage complete, coverage ${proc.coverage ?? "unknown"}.` : `Ingested in ${proc.run ?? "a batch"} with gaps: coverage ${proc.coverage ?? "unknown"}. Approve it again to run only what is unfinished, or accept it as it is - its note will say what was not examined.`),
        (proc.not_examined ?? []).length ? h("p", { class: "warn" }, `Not examined: ${proc.not_examined.join("; ")}.`) : null
      ) : st === "staged" || st === "deferred" ? h("p", { class: "note" }, "Captured: only what intake fetched has been read.") : st === "failed" && item.failure ? h("p", { class: "warn" }, `Ingestion failed at ${item.failure.stage}: ${item.failure.reason}`) : null;
      const intakeInfo = item.intake ?? {};
      const q = intakeInfo.quality ?? {};
      const ledger = (stages) => Object.entries(stages ?? {}).map(([k, v]) => `${k}: ${v}`).join(" \xB7 ");
      const capture = h(
        "div",
        {},
        Object.keys(intakeInfo.stages ?? {}).length ? h("p", { class: "dim" }, `Capture \u2014 ${ledger(intakeInfo.stages)}`) : null,
        Object.keys(proc.stages ?? {}).length ? h("p", { class: "dim" }, `Batch \u2014 ${ledger(proc.stages)}`) : null,
        // What capture found stays true, but its "Next:" is advice for a source the batch has not
        // yet run on. Once every batch stage is complete the step has happened.
        q.verdict && q.verdict !== "usable" ? Object.keys(proc.stages ?? {}).length && Object.values(proc.stages).every((v) => v === "complete") ? h("p", { class: "note" }, `At capture: ${q.reason}. The batch has since run.`) : h("p", { class: "warn" }, `${q.reason}. Next: ${q.next}.`) : null,
        item.possible_duplicate_of ? h("p", { class: "warn" }, `Possibly the same work as ${item.possible_duplicate_of}.`) : null,
        item.fit_screen ? h(
          "p",
          { class: "note" },
          `Screened against ${item.found_for?.brief ?? "its brief"}: `,
          h("strong", {}, String(item.fit_screen.verdict ?? item.fit_screen.status ?? "")),
          item.fit_screen.reason ? ` \u2014 ${item.fit_screen.reason}` : "",
          " (a fit judgement, kept apart from the description)"
        ) : null
      );
      clear(
        this.detail,
        h(
          "div",
          { class: "view-head" },
          h("strong", {}, item.name),
          item.canonical_url ? h("a", { href: item.canonical_url, target: "_blank", rel: "noreferrer noopener" }, "source \u2197") : null
        ),
        item.sensitivity === "review" ? h("p", { class: "warn" }, "\u2691 Marked sensitive: only a person accepts it, and only a person clears the mark.") : null,
        stage,
        st === "staged" && !item.revision_of ? h("p", { class: "note" }, "Approve for ingestion queues a full read. Accept as captured publishes the current material with its limited coverage.") : null,
        interrupted ? h(
          "div",
          { class: "warn", role: "note" },
          h("p", {}, "Acceptance was interrupted. Review the completed work before finishing with the same approved content. Changed content needs a source revision, not an overwrite."),
          h("p", {}, `Completed paths: ${(item.promotion_progress.completed_paths ?? []).join(", ") || "inspect the operation log"}.`),
          item.promotion_progress.source?.path ? h("a", { class: "wl", href: "#", onclick: (e) => {
            e.preventDefault();
            this.openNote(item.promotion_progress.source.path);
          } }, item.promotion_progress.source.path) : null,
          h("p", {}, "Original attachments remain in place. Rejecting or deferring does not undo completed copies or notes.")
        ) : null,
        !item.revision_of && (item.file || item.clean_file) ? h(
          "p",
          { class: "note" },
          "Accepting this source copies attachments to managed Sources files; original project files stay in place."
        ) : null,
        capture,
        this.labelControl(item),
        item.revision_of ? h(
          "p",
          { class: "note" },
          "A revision of an accepted note, ",
          h("a", { class: "wl", href: "#", onclick: (e) => {
            e.preventDefault();
            this.openNote(item.revision_of);
          } }, item.revision_of),
          item.revision_kind === "dik" ? `: its Data and Information records rebuilt. Accepting adds ${Object.keys(item.sections ?? {}).join(", ")} to that note, each labelled with where its claims come from; the note's own prose is untouched (the previous text is kept on this item). Rejecting leaves the note as it is.` : ": its whole text read. Accepting merges its Claims and Evidence & Limits into that note (the previous text is kept on this item); rejecting leaves the note as it is."
        ) : null,
        queued.length ? h(
          "p",
          { class: "warn" },
          `\u23F3 Waiting on a clerk model for: ${queued.join(", ")}. Choose a tier 3 model under Model, `,
          h("button", { class: "ghost", onclick: this.openModels }, "Configure reviewer model")
        ) : null,
        (item.intake_notes ?? []).length ? h("p", { class: "note" }, `Intake could not read everything: ${item.intake_notes.join("; ")}.`) : null,
        missing.length ? h("p", { class: "warn" }, `Still missing before this is catalogued fully: ${missing.join(", ")}.`) : null,
        h(
          "div",
          { class: "columns" },
          h(
            "div",
            {},
            h("label", { class: "f", for: "lib-bl" }, interrupted ? "Bottom Line (previously approved; review it)" : draft.bottom_line ? `Bottom Line (drafted by ${draft.model || "the clerk"}; edit it)` : "Bottom Line"),
            // ACCEPT-02, 2026-11-19: a draft the clerk was not confident in is kept, not hidden; a
            // person confirms or rewrites it before it is accepted.
            draftNeedsReview && draft.bottom_line ? h("p", { class: "warn" }, "Check this draft and its conditions against the evidence before accepting.") : null,
            bottom,
            h("label", { class: "f", for: "lib-solves" }, "What it solves"),
            solves,
            draft.bottom_line_quote || draft.what_it_solves_quote ? h(
              "details",
              { class: "review-evidence", open: draftNeedsReview },
              h("summary", {}, "Excerpts used by the Clerk"),
              draft.bottom_line_quote ? h("blockquote", {}, draft.bottom_line_quote) : null,
              draft.what_it_solves_quote && draft.what_it_solves_quote !== draft.bottom_line_quote ? h("blockquote", {}, draft.what_it_solves_quote) : null
            ) : null,
            isModel ? h(
              "div",
              {},
              h("label", { class: "f" }, "Best for (a clerk's first guess; confirm or correct it)"),
              h("div", { class: "seg", role: "group", "aria-label": "Best for" }, bestForButtons),
              h("label", { class: "f" }, "Suggested tier (a first guess)"),
              h("div", { class: "seg", role: "group", "aria-label": "Suggested tier" }, tierButtons)
            ) : null,
            (draft.dropped ?? []).length ? h("p", { class: "note" }, `Draft checks: ${draft.dropped.join("; ")}`) : null,
            reason,
            h(
              "div",
              { class: "row2" },
              buttons,
              st === "processing" || interrupted ? null : h("button", { class: "ghost push", onclick: draftIt }, draft.bottom_line ? "Redraft" : "Draft with the clerk")
            ),
            h(
              "div",
              { class: "row2" },
              h("span", { class: "note inline" }, readLine),
              st !== "processing" && !interrupted && (!dr || readCount < dr.chunks) ? h(
                "button",
                { class: "ghost", onclick: readIt, title: "Claims and limits from every part, with pages; terms; and any reasoning stance the text teaches, staged as a lens" },
                dr ? "Continue deep read" : "Deep read"
              ) : null
            ),
            status
          ),
          h(
            "details",
            { class: "review-evidence", open: this.evidenceMode.value === "beside" },
            h("summary", {}, "View source evidence"),
            sections.length ? h("label", { class: "f" }, "What was read") : null,
            sections.length ? h("div", { class: "sections" }, sections.map(([heading, body]) => h("section", {}, h("h4", {}, heading), render(body, this.openNote)))) : null,
            h("label", { class: "f" }, "Evidence"),
            h("pre", { class: "evidence" }, String(item.evidence_text ?? ""))
          )
        )
      );
    }
    showLens(item) {
      const p = { ...item.proposal ?? {}, ...item };
      const origin = p.provenance ?? {};
      const ORIGIN_LABEL = {
        source: "from the source",
        model: "drafted by the model",
        pack: "written by the pack's author",
        person: "edited by you",
        "model+source": "drafted by the model, each with a source quote",
        "pack+source": "written by the pack's author, each with a source quote"
      };
      const head = (label, field) => h(
        "h4",
        {},
        label,
        origin[field] ? h("span", { class: `origin origin-${origin[field].replace("+", "-")}` }, ORIGIN_LABEL[origin[field]] ?? origin[field]) : null
      );
      const list2 = (label, items, field = "") => items?.length ? h("div", {}, head(label, field), h("ul", {}, items.map((t) => h("li", {}, t)))) : null;
      const groundedList = (label, items, field = "") => items?.length ? h("div", {}, head(label, field), h("ul", {}, items.map((it) => h(
        "li",
        {},
        it.what ?? it.question ?? "",
        it.because ? h("blockquote", { class: "lens-quote small" }, it.because) : null,
        it.confirmed_by ? h(
          "p",
          { class: "note" },
          "Answered elsewhere in the text: ",
          it.confirmed_by.claim,
          it.confirmed_by.locator ? ` (${it.confirmed_by.locator})` : ""
        ) : null
      )))) : null;
      const quotes = p.quotes?.length ? p.quotes : p.source_quote ? [{ quote: p.source_quote, locator: p.locator }] : [];
      const inContext = (q) => h(
        "blockquote",
        { class: "lens-quote" },
        q.before ? h("span", { class: "quote-context" }, `\u2026${q.before}`) : null,
        h("mark", {}, q.quote),
        q.after ? h("span", { class: "quote-context" }, `${q.after}\u2026`) : null,
        q.locator ? h("cite", {}, ` \u2014 ${q.locator}`) : null
      );
      const trace = Object.entries(p.trace ?? {});
      const reason = h("input", {
        type: "text",
        placeholder: "Reason (for a rejection or deferral)",
        "aria-label": "Reason"
      });
      const status = h("div", { role: "status" });
      const editable = [
        ["name", "Name", false],
        ["catches", "The failure it catches", true],
        ["applies_when", "Applies when", true],
        ["not_when", "Not when", true],
        ["prompt_fragment", "The instruction a model would adopt", true],
        ["materials", "Material tags (comma-separated: paper, repository\u2026)", false],
        ["tasks", "Task tags (comma-separated: assess, design, debug\u2026)", false]
      ];
      const initial = (key) => Array.isArray(p[key]) ? p[key].join(", ") : String(p[key] ?? "");
      const inputs = editable.map(([key, label, long]) => {
        const el = long ? h("textarea", { class: "f", rows: key === "prompt_fragment" ? 4 : 2 }) : h("input", { type: "text", class: "f" });
        el.value = initial(key);
        el.id = `lens-edit-${key}`;
        return { key, el, row: h("div", {}, h("label", { class: "f", for: el.id }, label), el) };
      });
      const edits = () => Object.fromEntries(inputs.filter((i) => i.el.value.trim() !== initial(i.key).trim()).map((i) => [i.key, i.el.value.trim()]));
      const decide = (d) => async () => {
        try {
          const changed = d === "accept" ? edits() : {};
          const out = await this.api.tool("staging_decide", {
            item_ids: [item.id],
            decision: d,
            reason: reason.value,
            ...item.staged_revision ? { staged_revision: item.staged_revision } : {},
            ...Object.keys(changed).length ? { fields: changed } : {}
          });
          const r = (out.results ?? [])[0] ?? out;
          if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error));
          this.selected = "";
          await this.load();
          this.detailLocked = true;
          clear(this.detail, h(
            "p",
            { class: "ok", role: "status" },
            `${p.name}: ${d === "accept" ? "accepted into the lens store" : d === "reject" ? "rejected" : "deferred"}.`
          ));
        } catch (e) {
          this.decisionError(status, item.id, e);
        }
      };
      const source = p.source ? h("a", { class: "wl", href: "#", onclick: (e) => {
        e.preventDefault();
        this.openNote(p.source);
      } }, p.source) : "an unknown source";
      clear(
        this.detail,
        h("div", { class: "view-head" }, h("strong", {}, p.name ?? item.id)),
        h(
          "p",
          {},
          "A reasoning stance drawn from ",
          source,
          quotes.length > 1 ? ` (${quotes.length} passages)` : p.locator ? ` (${p.locator})` : "",
          "."
        ),
        p.level === "document" ? h(
          "div",
          { class: "note" },
          h("p", {}, "Drawn from the whole text, not one passage: it rests on these claims from different parts."),
          h("ul", {}, (p.rests_on ?? []).map((r) => h("li", {}, r)))
        ) : null,
        origin.quotes ? h(
          "p",
          { class: "dim small" },
          quotes.length === 1 ? "Source passage" : "Source passages",
          h("span", { class: "origin origin-source" }, "from the source"),
          " \u2014 highlighted within surrounding context."
        ) : null,
        ...quotes.map(inContext),
        p.topic_warning ? h("p", { class: "note err" }, "No situation outside the source's own subject survived as a transfer: this may be a topic rather than a reusable stance.") : null,
        p.challenge?.verdict ? h(
          "p",
          { class: "note", title: p.challenge.reason ? String(p.challenge.reason) : void 0 },
          p.challenge.verdict === "holds" ? "Validation passed: stance grounded in the source" : p.challenge.verdict === "fails" ? `Validation flagged${p.challenge.reason ? `: ${p.challenge.reason}` : ""}` : `Validation: ${p.challenge.verdict}${p.challenge.reason ? ` \u2014 ${p.challenge.reason}` : ""}`
        ) : null,
        p.resembles ? h("p", { class: "note" }, `Resembles a lens you already accepted: ${p.resembles.name}. Reject this one if it adds nothing.`) : null,
        p.perspective ? h("div", {}, head("The stance", "perspective"), h("p", {}, p.perspective)) : null,
        groundedList("Weighs", p.attends_to, "attends_to"),
        list2("Lets fade", p.deprioritizes, "deprioritizes"),
        p.role_purpose ? h("div", {}, head("As a role", "role_purpose"), h("p", {}, p.role_purpose)) : null,
        list2("Brings", p.role_capabilities, "role_capabilities"),
        list2("Expected of it", p.role_expectations, "role_expectations"),
        list2("Also fits", p.transfers_to, "transfers_to"),
        groundedList("Ask this of a similar artifact", p.probes, "probes"),
        p.catches ? h("div", {}, head("The failure this catches", "catches"), h("p", {}, p.catches)) : null,
        p.applies_when || p.not_when ? h(
          "div",
          {},
          head("When to reach for it", p.applies_when ? "applies_when" : "not_when"),
          p.applies_when ? h("p", {}, "Applies when: ", p.applies_when) : null,
          p.not_when ? h("p", {}, "Not when: ", p.not_when) : null
        ) : null,
        p.prompt_fragment ? h(
          "div",
          {},
          head("The instruction a model would adopt", "prompt_fragment"),
          h("blockquote", { class: "lens-instruction" }, p.prompt_fragment)
        ) : null,
        trace.length ? h(
          "details",
          {},
          h("summary", {}, "How this was drafted"),
          h("ul", {}, trace.map(([step, model]) => h("li", {}, `${step}: `, h("code", {}, model || "unknown model"))))
        ) : null,
        h("p", { class: "note" }, "Check the stance is really in the quoted passage(s) before accepting it."),
        h("details", {}, h("summary", {}, "Edit before accepting"), inputs.map((i) => i.row)),
        reason,
        h(
          "div",
          { class: "row2" },
          h("button", { class: "primary", onclick: decide("accept") }, "Accept"),
          h("button", { class: "ghost", onclick: decide("reject") }, "Reject"),
          h("button", { class: "ghost", onclick: decide("defer") }, "Defer")
        ),
        status,
        h(
          "details",
          {},
          h("summary", {}, "The raw proposal"),
          h("pre", { class: "evidence" }, JSON.stringify(item.proposal ?? item, null, 1))
        )
      );
    }
    showConcept(item) {
      const usages = item.usages ?? [];
      const sources = item.sources ?? [];
      const definition = h("textarea", {
        class: "f",
        id: "lib-def",
        placeholder: "In your own words: what this term or pattern means. Never drafted for you."
      });
      const kindSel = h(
        "select",
        { "aria-label": "Concept kind" },
        h("option", { value: "term" }, "term"),
        h("option", { value: "pattern" }, "pattern")
      );
      const imported = item.imported;
      const aliases = h("input", {
        type: "text",
        placeholder: "Aliases, comma-separated (optional)",
        "aria-label": "Aliases"
      });
      const related = h("input", {
        type: "text",
        placeholder: "Related concepts, comma-separated (optional)",
        "aria-label": "Related"
      });
      const reason = h("input", {
        type: "text",
        placeholder: "Reason (for a rejection or deferral)",
        "aria-label": "Reason"
      });
      const status = h("div", { role: "status" });
      const split = (v) => v.split(",").map((s) => s.trim()).filter(Boolean);
      if (imported) {
        definition.value = imported.definition ?? "";
        kindSel.value = imported.concept_kind ?? "term";
        aliases.value = (imported.aliases ?? []).join(", ");
        related.value = (imported.related ?? []).join(", ");
      }
      const decide = (d) => async () => {
        if (d === "accept" && !definition.value.trim()) {
          clear(status, h("p", { class: "error" }, "A Definition, in your own words, is needed to accept a concept."));
          return;
        }
        try {
          const out = await this.api.tool("staging_decide", {
            item_ids: [item.id],
            decision: d,
            reason: reason.value,
            ...item.staged_revision ? { staged_revision: item.staged_revision } : {},
            ...d === "accept" ? { fields: {
              definition: definition.value,
              concept_kind: kindSel.value,
              aliases: split(aliases.value),
              related: split(related.value)
            } } : {}
          });
          const r = (out.results ?? [])[0] ?? out;
          if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error));
          this.selected = "";
          await this.load();
          this.detailLocked = true;
          clear(this.detail, h(
            "p",
            { class: "ok", role: "status" },
            `${item.name}: ${d === "accept" ? "accepted as a Concept note" : d === "reject" ? "rejected" : "deferred"}.`
          ));
        } catch (e) {
          this.decisionError(status, item.id, e);
        }
      };
      clear(
        this.detail,
        h("div", { class: "view-head" }, h("strong", {}, item.name ?? item.id)),
        h(
          "p",
          {},
          `Seen across ${sources.length} source${sources.length === 1 ? "" : "s"}: `,
          sources.flatMap((s, i) => [i ? ", " : "", h("a", {
            class: "wl",
            href: "#",
            onclick: (e) => {
              e.preventDefault();
              this.openNote(s);
            }
          }, s)])
        ),
        h("h4", {}, "Usages"),
        h("ul", {}, usages.map((u) => h(
          "li",
          {},
          h("blockquote", { class: "lens-quote small" }, u.sentence),
          h("cite", {}, ` \u2014 ${u.source}`)
        ))),
        h("p", { class: "note" }, "Nothing above is drafted: the Definition below is your own words, the one part of a concept note this catalogue never writes for you."),
        h("label", { class: "f", for: "lib-def" }, "Definition"),
        definition,
        h("label", { class: "f" }, "Kind"),
        kindSel,
        aliases,
        related,
        reason,
        h(
          "div",
          { class: "row2" },
          h("button", { class: "primary", onclick: decide("accept") }, "Accept"),
          h("button", { class: "ghost", onclick: decide("reject") }, "Reject"),
          h("button", { class: "ghost", onclick: decide("defer") }, "Defer")
        ),
        status
      );
    }
    /** A proposed topic, as the library's own sources suggest it (R8). It is reviewed here;
     * accepting, renaming or merging it into the taxonomy is done in Settings → Topics & organisation. */
    /** V1's Applications and branch offerings: the note as V1 wrote it, into its V2 folder. */
    showImport(item) {
      const reason = h("input", {
        type: "text",
        placeholder: "Reason (for a rejection or deferral)",
        "aria-label": "Reason"
      });
      const status = h("div", { role: "status" });
      const decide = (d) => async () => {
        try {
          const out = await this.api.tool("staging_decide", {
            item_ids: [item.id],
            decision: d,
            reason: reason.value,
            ...item.staged_revision ? { staged_revision: item.staged_revision } : {}
          });
          const r = (out.results ?? [])[0] ?? out;
          if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.refused ?? out.detail ?? out.error ?? r.error));
          this.selected = "";
          await this.load();
          this.detailLocked = true;
          clear(this.detail, h(
            "p",
            { class: "ok", role: "status" },
            `${item.name}: ${d === "accept" ? `written to ${item.target}` : d === "reject" ? "rejected" : "deferred"}.`
          ));
        } catch (e) {
          this.decisionError(status, item.id, e);
        }
      };
      clear(
        this.detail,
        h("div", { class: "view-head" }, h("strong", {}, item.name ?? item.id)),
        h("p", { class: "dim" }, `From V1 ${item.imported_from?.path ?? ""} - accepting writes it to ${item.target}, as V1 wrote it. V1's whole note is also kept as evidence.`),
        h("pre", { class: "import-body" }, String(item.body ?? "").slice(0, 4e3)),
        reason,
        h(
          "div",
          { class: "row2 tight" },
          h("button", { class: "primary", onclick: decide("accept") }, "Accept"),
          h("button", { class: "ghost", onclick: decide("defer") }, "Defer"),
          h("button", { class: "ghost", onclick: decide("reject") }, "Reject")
        ),
        status
      );
    }
    showTopic(item) {
      const reason = h("input", {
        type: "text",
        placeholder: "Reason (for a rejection or deferral)",
        "aria-label": "Reason"
      });
      const status = h("div", { role: "status" });
      const decide = (d) => async () => {
        try {
          const out = await this.api.tool("staging_decide", { item_ids: [item.id], decision: d, reason: reason.value });
          const r = (out.results ?? [])[0] ?? out;
          if (out.error || r.error || r.refused) throw new Error(String(r.detail ?? r.error ?? out.detail ?? out.error));
          this.selected = "";
          await this.load();
          this.detailLocked = true;
          clear(this.detail, h("p", { class: "ok", role: "status" }, `${item.name}: ${d === "reject" ? "rejected" : "deferred"}.`));
        } catch (e) {
          clear(status, h("p", { class: "error" }, e.message));
        }
      };
      const members = item.members ?? [];
      clear(
        this.detail,
        h("div", { class: "view-head" }, h("strong", {}, item.name)),
        h("p", {}, item.what_belongs ?? ""),
        item.acceptance_progress ? h(
          "p",
          { class: "warn" },
          `Partly applied. Completed: ${(item.acceptance_progress.completed_paths ?? []).join(", ")}. Finish acceptance in Settings \u2192 Topics & organisation after review. Rejecting or deferring does not undo those writes.`
        ) : null,
        item.duplicate_of ? h("p", { class: "warn" }, `Close to a topic you already have: ${item.duplicate_of}. Merge rather than add?`) : null,
        h("p", { class: "dim" }, `${item.coverage?.sources ?? members.length} of the ${item.coverage?.of ?? "?"} sources considered \xB7 proposed by ${item.proposed_by ?? "the clerk"}`),
        (item.aliases ?? []).length ? h("p", {}, h("strong", {}, "Also called: "), item.aliases.join(", ")) : null,
        h("h4", {}, "Sources it would hold"),
        h("p", {}, members.flatMap((s, i) => [i ? ", " : "", h("a", {
          class: "wl",
          href: "#",
          onclick: (e) => {
            e.preventDefault();
            this.openNote(s);
          }
        }, s)])),
        h("p", { class: "note" }, "A proposal only: the topic list changes when you accept, rename or merge it in Settings \u2192 Topics & organisation."),
        reason,
        h(
          "div",
          { class: "row2" },
          h("button", { class: "ghost", onclick: decide("reject") }, "Reject"),
          h("button", { class: "ghost", onclick: decide("defer") }, "Defer")
        ),
        status
      );
    }
    /** A reference in the intake queue, not yet fetched, or whose capture failed (R7). */
    showQueued(item) {
      const reason = h("input", { type: "text", placeholder: "Why remove it", "aria-label": "Reason" });
      const status = h("div", { role: "status" });
      const act = (tool, args, done) => async () => {
        try {
          const out = await this.api.tool(tool, args);
          const r = (out.results ?? [])[0] ?? out;
          if (out.error || r.error) throw new Error(String(r.error ?? out.detail ?? out.error));
          this.selected = "";
          await this.load();
          this.detailLocked = true;
          clear(this.detail, h("p", { class: "ok", role: "status" }, `${item.ref}: ${done}`));
        } catch (e) {
          clear(status, h("p", { class: "error" }, e.message));
        }
      };
      const remove = () => reason.value.trim() ? act("queue_remove", { item_ids: [item.id], reason: reason.value }, "removed; kept in quarantine with your reason.")() : clear(status, h("p", { class: "error" }, "Say why it is removed."));
      const f = item.found_for ?? {};
      clear(
        this.detail,
        h("div", { class: "view-head" }, h("strong", {}, item.ref)),
        h("p", {}, item.status === "failed" ? "Its capture failed: nothing was fetched." : "Queued for capture: not yet fetched."),
        item.failure ? h("p", { class: "warn" }, (() => {
          const stg = String(item.failure.stage ?? "").trim();
          const rsn = String(item.failure.reason ?? "").trim();
          return stg && !rsn.toLowerCase().startsWith(`${stg.toLowerCase()}:`) ? `${stg}: ${rsn}` : rsn || stg;
        })()) : null,
        item.note ? h("p", {}, h("strong", {}, "Why: "), item.note) : null,
        h("p", { class: "dim" }, [
          item.requested_by ? `asked by ${item.requested_by}` : "",
          f.session ? `for ${f.session}${f.brief ? ` / ${f.brief}` : ""}` : "",
          item.queued_at ? `queued ${String(item.queued_at).slice(0, 10)}` : ""
        ].filter(Boolean).join(" \xB7 ")),
        reason,
        h(
          "div",
          { class: "row2" },
          item.status === "failed" ? h("button", { class: "primary", onclick: act("queue_retry", { item_ids: [item.id] }, "queued again.") }, "Retry capture") : null,
          h("button", { class: "ghost", onclick: remove }, "Remove from queue")
        ),
        status
      );
    }
  };
  var INTENTS = [
    ["all", "All \u2014 everything, grouped"],
    ["donor", "Reusable sources"],
    ["orient", "Topics & overview"],
    ["pattern", "Design patterns"],
    ["technique", "How a technique works"],
    ["data", "Datasets"],
    ["precedent", "Prior work"],
    ["made", "What this library made"],
    ["in_text", "Inside document text"]
  ];
  var FILTERED = /* @__PURE__ */ new Set(["all", "donor", "orient", "data"]);
  var GROUP_LABEL = {
    orient: "Sources",
    pattern: "Patterns",
    made: "What this library made"
  };
  var Search = class {
    constructor(api, openNote, openStaged = () => {
    }, openSession = () => {
    }) {
      this.api = api;
      this.openNote = openNote;
      this.openStaged = openStaged;
      this.openSession = openSession;
      this.el = h("div", { class: "view search" });
      this.facets = h("div", { class: "facets", "aria-label": "Filters" });
      this.results = h("div", { class: "results", "aria-live": "polite" });
      this.chosen = {};
      this.last = { query: "", intent: "all", age: 0 };
      this.requestGeneration = 0;
      // The library, or the library's work: staging, the threads, what was used and written
      this.scope = "library";
      const query = h("input", { type: "search", placeholder: "What are you looking for?", "aria-label": "Search query" });
      const intent = h(
        "select",
        { "aria-label": "Intent" },
        INTENTS.map(([v, label]) => h("option", { value: v }, label))
      );
      const age = h(
        "select",
        { "aria-label": "Source date" },
        [["0", "any date"], ["365", "within a year"], ["1095", "within 3 years"]].map(([v, label]) => h("option", { value: v }, label))
      );
      const split = h("div", { class: "split" }, this.facets, this.results);
      this.split = split;
      const run = () => this.scope === "library" ? this.run(query.value, intent.value, Number(age.value)) : this.runWork(query.value);
      const scope = h("select", { "aria-label": "Search in", onchange: () => {
        this.requestGeneration += 1;
        this.scope = scope.value;
        const lib = this.scope === "library";
        intent.style.display = age.style.display = lib ? "" : "none";
        this.facets.hidden = !lib;
        this.split.classList.toggle(cls("no-facets"), !lib);
        clear(this.facets);
        if (query.value.trim()) void run();
        else clear(this.results, h("p", { class: "dim" }, `Enter a search term above to search ${lib ? "the library" : this.scope}.`));
      } }, [
        ["library", "the library"],
        ["staging", "staging"],
        ["sessions", "sessions"],
        ["activity", "activity"]
      ].map(([v, label]) => h("option", { value: v }, label)));
      intent.onchange = () => {
        if (query.value.trim()) void run();
      };
      age.onchange = () => {
        if (query.value.trim()) void run();
      };
      this.queryInput = query;
      this.scopeSelect = scope;
      this.intentSelect = intent;
      query.onkeydown = (e) => {
        if (e.key === "Enter") run();
      };
      clear(this.results, h("p", { class: "dim" }, "Search across sources, concepts, and notes. Press Enter to run a search."));
      this.el.append(
        h("div", { class: "view-head" }, h("strong", {}, "Search")),
        h("div", { class: "row2 tight search-bar" }, query, h("button", { class: "primary", onclick: run }, "Search")),
        h("div", { class: "search-filters", role: "group", "aria-label": "Search filters" }, scope, intent, age),
        split
      );
    }
    /** Jump straight to library search with a pre-filled query (e.g. from Staging). */
    searchFor(term) {
      this.queryInput.value = term;
      this.scopeSelect.value = "library";
      this.scopeSelect.dispatchEvent(new Event("change"));
      this.queryInput.focus();
    }
    activity() {
      const scope = this.el.querySelector('select[aria-label="Search in"]');
      scope.value = "activity";
      scope.dispatchEvent(new Event("change"));
      this.focus();
    }
    focus() {
      this.el.querySelector("input")?.focus();
    }
    /** Staging, sessions or activity (search_work): where was that seen? */
    async runWork(query) {
      const generation = ++this.requestGeneration;
      const requestScope = this.scope;
      if (!query.trim()) {
        clear(this.facets);
        clear(this.results, h("p", { class: "dim" }, `Enter a search term to search ${requestScope}.`));
        this.queryInput.focus();
        return;
      }
      clear(this.facets);
      clear(this.results, h("p", { class: "dim" }, "Searching\u2026"));
      try {
        const out = await this.api.tool("search_work", { query, scope: requestScope });
        if (generation !== this.requestGeneration || requestScope !== this.scope) return;
        if (out.error) throw new Error(String(out.detail ?? out.error));
        const rows = out.results ?? [];
        const when2 = (w) => String(w ?? "").slice(0, 10);
        const row = (r) => requestScope === "staging" ? h(
          "div",
          { class: "tile" },
          h(
            "button",
            {
              class: "tile-btn",
              type: "button",
              onclick: () => this.openStaged(String(r.kind ?? "source"), String(r.id ?? ""), String(r.status ?? ""))
            },
            h("strong", {}, r.name || r.id),
            " ",
            h("span", { class: "dim" }, `\xB7 ${r.kind} \xB7 ${r.status} \xB7 ${when2(r.when)}`)
          )
        ) : requestScope === "sessions" ? h(
          "div",
          { class: "tile" },
          h(
            "button",
            {
              class: "tile-btn",
              type: "button",
              onclick: () => this.openSession(String(r.session ?? r.id ?? ""))
            },
            h("strong", {}, r.question || r.session),
            " ",
            h("span", { class: "dim" }, `\xB7 ${r.purpose} \xB7 ${r.status} in ${r.phase} \xB7 ${when2(r.when)} \xB7 ${r.session}`)
          )
        ) : h(
          "div",
          { class: "tile" },
          `${r.what} `,
          h("a", { class: "wl", href: "#", onclick: (e) => {
            e.preventDefault();
            this.openNote(r.target);
          } }, r.target),
          h("span", { class: "dim" }, `${r.detail && r.detail !== r.target ? ` \xB7 ${r.detail}` : ""} \xB7 ${when2(r.when)} \xB7 ${r.session}`)
        );
        clear(this.results, rows.length ? rows.map(row) : h("p", { class: "dim" }, `Nothing in ${requestScope} matches.`));
      } catch (e) {
        if (generation !== this.requestGeneration || requestScope !== this.scope) return;
        clear(this.results, h("p", { class: "error" }, e.message));
      }
    }
    async run(query, intent, age = this.last.age) {
      const generation = ++this.requestGeneration;
      if (!query.trim()) {
        clear(this.facets);
        clear(this.results, h("p", { class: "dim" }, "Enter a search term to search the library."));
        this.queryInput.focus();
        return;
      }
      if (query !== this.last.query || intent !== this.last.intent) this.chosen = {};
      this.last = { query, intent, age };
      clear(this.results, h("p", { class: "dim" }, "Searching\u2026"));
      const constraints = FILTERED.has(intent) ? Object.fromEntries(Object.entries(this.chosen).map(([axis, values]) => [axis, [...values]])) : {};
      try {
        const out = await this.api.tool("search", {
          query,
          intent,
          limit: 20,
          constraints,
          ...age ? { max_age_days: age } : {}
        });
        if (generation !== this.requestGeneration || this.scope !== "library") return;
        if (out.error) throw new Error(String(out.detail ?? out.error));
        this.paintFacets(out, intent);
        this.paintResults(out, query, intent);
      } catch (e) {
        if (generation !== this.requestGeneration || this.scope !== "library") return;
        clear(this.results, h("p", { class: "error" }, e.message));
      }
    }
    paintFacets(out, intent) {
      const axes = Object.entries(out.facets ?? {});
      const picked = Object.values(this.chosen).reduce((n, v) => n + v.length, 0);
      const toggle = (axis, value) => () => {
        const now = new Set(this.chosen[axis] ?? []);
        if (now.has(value)) now.delete(value);
        else now.add(value);
        this.chosen = { ...this.chosen, [axis]: [...now] };
        if (!now.size) delete this.chosen[axis];
        void this.run(this.last.query, this.last.intent);
      };
      clear(
        this.facets,
        !FILTERED.has(intent) ? h("p", { class: "dim" }, "Filters apply to sources: choose everything, donor, orient or data.") : axes.length || picked ? null : h("p", { class: "dim" }, "Filters appear here from what the search returns."),
        picked ? h(
          "button",
          { class: "ghost", onclick: () => {
            this.chosen = {};
            void this.run(this.last.query, this.last.intent);
          } },
          `Clear filters (${picked})`
        ) : null,
        // A chosen value stays listed even when it now matches nothing, so it can be cleared.
        Object.entries(this.chosen).filter(([axis]) => !axes.some(([a]) => a === axis)).map(([axis, values]) => h(
          "div",
          { class: "facet" },
          h("h4", {}, axis.replace(/_/g, " ")),
          values.map((v) => h("button", { class: "chip", "aria-pressed": "true", onclick: toggle(axis, v) }, `${v} \u2715`))
        )),
        axes.map(([axis, values]) => h(
          "div",
          { class: "facet" },
          h("h4", {}, axis.replace(/_/g, " ")),
          values.slice(0, 12).map((v) => h("button", {
            class: "chip",
            "aria-pressed": String((this.chosen[axis] ?? []).includes(v.value)),
            onclick: toggle(axis, v.value)
          }, `${v.value} `, h("span", { class: "dim" }, String(v.count))))
        ))
      );
    }
    paintResults(out, query, intent) {
      const rows = out.results ?? [];
      const feedback = (r, verdict, rank) => this.api.tool("search_feedback", { query, note: r.name, verdict, intent: r.fields?.intent ?? intent, rank }).catch(() => void 0);
      const tile = (r, rank) => {
        const f = r.fields ?? {};
        const virtualTopic = r.kind === "topic" && !f.path && !f.note;
        const headControl = virtualTopic ? h("button", {
          class: "wl",
          type: "button",
          title: `Filter library search by topic: ${r.name}`,
          onclick: () => {
            const nextIntent = FILTERED.has(intent) ? intent : "all";
            if (nextIntent !== intent) this.intentSelect.value = nextIntent;
            this.chosen = { ...this.chosen, topic: [String(r.name)] };
            void this.run(this.last.query, nextIntent, this.last.age);
          }
        }, r.name) : h("a", { class: "wl", href: "#", onclick: (e) => {
          e.preventDefault();
          void feedback(r, "opened", rank);
          this.openNote(f.path ?? f.note ?? r.name);
        } }, r.name);
        const card = h(
          "div",
          { class: "tile" },
          h(
            "div",
            { class: "tile-head" },
            headControl,
            " ",
            h("span", { class: "dim" }, [r.kind, f.kind && f.kind !== r.kind ? f.kind : "", f.topic].filter(Boolean).join(" \xB7 ")),
            f.read_depth ? " " : null,
            f.read_depth ? h("span", {
              class: `depth ${String(f.read_depth).split(" ")[0]}`,
              title: (f.not_examined ?? []).join("; ") || "how much of the source was read"
            }, `read: ${f.read_depth}`) : null
          ),
          f.bottom_line ? h("p", {}, f.bottom_line) : f.excerpt ? h("p", {}, f.excerpt) : null,
          h("small", { class: "dim" }, inline(String(r.why ?? ""), this.openNote)),
          // The grains beneath a source (SM-2/3/4): where inside it, how to reach it, what
          // it relates to - shown beside the result, never folded into its rank.
          (f.components ?? []).length ? h(
            "p",
            { class: "inside" },
            "Inside: ",
            f.components.map((c, i) => h(
              "span",
              {},
              i ? " \xB7 " : "",
              h("code", {}, c.address),
              h("span", { class: "dim" }, ` (${(c.matched ?? []).join(", ")})`)
            ))
          ) : null,
          (f.access_points ?? []).length ? h(
            "div",
            { class: "access" },
            f.access_points.map((p) => h("div", {}, h("code", {}, p.url), h(
              "span",
              { class: "dim" },
              p.checked_at === "never" ? " \xB7 not checked" : ` \xB7 ${p.reachable ? "answered" : "did not answer"} (${p.status}) \xB7 checked ${String(p.checked_at).slice(0, 10)}`
            ))),
            h("button", { class: "ghost", onclick: async () => {
              await this.api.tool("verify_access", { source: r.name });
              void this.run(this.last.query, this.last.intent);
            } }, "Check access")
          ) : null,
          (f.examples ?? []).length || (f.neighbours ?? []).length ? h(
            "p",
            { class: "dim" },
            (f.examples ?? []).length ? "Used by: " : "",
            (f.examples ?? []).flatMap((n, i) => [i ? ", " : "", h("a", { class: "wl", href: "#", onclick: (e) => {
              e.preventDefault();
              this.openNote(n);
            } }, n)]),
            (f.neighbours ?? []).length ? `${(f.examples ?? []).length ? " \xB7 " : ""}Near: ${f.neighbours.join(", ")}` : ""
          ) : null,
          h(
            "div",
            { class: "row2 tight" },
            h("button", { class: "ghost", title: "Logged only: it never changes ranking", onclick: () => {
              void feedback(r, "dismissed", rank);
              card.classList.add(cls("dismissed"));
            } }, "Not relevant")
          )
        );
        return card;
      };
      const isVirtualTopic = (r) => r.kind === "topic" && !r.fields?.path && !r.fields?.note;
      const virtualTopics = rows.filter(isVirtualTopic);
      const contentRows = rows.filter((r) => !isVirtualTopic(r));
      const rawGroups = intent === "all" ? (out.ran ?? []).map((i) => [i, contentRows.filter((r) => r.fields?.intent === i)]) : [["", contentRows]];
      const visibleGroups = intent === "all" ? rawGroups.filter(([, rs]) => rs.length > 0) : rawGroups;
      const emptyLabels = intent === "all" ? rawGroups.filter(([, rs]) => rs.length === 0).map(([i]) => GROUP_LABEL[i] ?? i) : [];
      const topicBar = virtualTopics.length ? h(
        "div",
        { class: "related-topics" },
        h("span", { class: "dim" }, "Related topics:"),
        virtualTopics.map((r) => h("button", {
          class: "chip",
          type: "button",
          title: `Filter library search by topic: ${r.name}`,
          onclick: () => {
            const nextIntent = FILTERED.has(intent) ? intent : "all";
            if (nextIntent !== intent) this.intentSelect.value = nextIntent;
            this.chosen = { ...this.chosen, topic: [String(r.name)] };
            void this.run(this.last.query, nextIntent, this.last.age);
          }
        }, r.name, r.fields?.count ? h("span", { class: "dim" }, String(r.fields.count)) : null))
      ) : null;
      const removed = out.removed_by_filters ?? [];
      clear(
        this.results,
        h("p", { class: "verdict" }, String(out.coverage?.sentence ?? out.verdict ?? "")),
        removed.length ? h("p", { class: "warn" }, `Your filters removed these top candidates: ${removed.join(", ")}.`) : null,
        topicBar,
        contentRows.length ? visibleGroups.map(([i, rs]) => h(
          "section",
          { class: "group" },
          i ? h("h3", {}, `${GROUP_LABEL[i] ?? i} \xB7 ${rs.length}`) : null,
          rs.map((r, n) => tile(r, n + 1))
        )) : h("p", { class: "dim" }, "Nothing held matches."),
        emptyLabels.length && contentRows.length ? h("p", { class: "dim small" }, `No matches in ${emptyLabels.join(", ")}.`) : null,
        out.ran ? h("p", { class: "dim small" }, `Ran: ${out.ran.join(", ")} \u2014 each answers in its own shape.`) : null,
        out.next_step ? h("p", { class: "note" }, String(out.next_step)) : null
      );
    }
  };

  // src/main.ts
  function actionOutputs(outputs) {
    if (!outputs || typeof outputs !== "object") return "";
    const parts = Object.entries(outputs).filter(([k, v]) => k !== "errors" && v !== null && v !== void 0 && v !== "").slice(0, 6).map(([k, v]) => `${k.replace(/_/g, " ")} ${Array.isArray(v) ? v.length : typeof v === "object" ? Object.keys(v).length : String(v).length > 40 ? `${String(v).slice(0, 39)}\u2026` : String(v)}`);
    return parts.length ? ` \xB7 ${parts.join(", ")}` : "";
  }
  function humanizeRunError(raw) {
    const text = String(raw ?? "").trim();
    if (!text) return "";
    return text.replace(
      /;\s*create_project first\b|:\s*create_project first\b/gi,
      " \u2014 create a pursuit (project) first"
    );
  }
  function relinkChat(log, oldName, newName, open) {
    log.querySelectorAll(sel("a.wl")).forEach((a) => {
      const target = a.title;
      const parts = target.split("/");
      if (parts[parts.length - 1].replace(/\.md$/i, "").toLowerCase() !== oldName.toLowerCase()) return;
      parts[parts.length - 1] = newName;
      const label = a.textContent === oldName ? newName : a.textContent ?? newName;
      a.replaceWith(link(parts.join("/"), label, open));
    });
  }
  var App = class {
    constructor(root, opts) {
      this.root = root;
      this.ids = claimInstance();
      this.state = {};
      // Bumped whenever this tab learns newer tiers than a fetch in flight could
      // hold (its own pick, or a `tiers_changed` event): a `/api/state` answer
      // requested before that must not put the older tiers back.
      this.tiersEpoch = 0;
      this.effects = /* @__PURE__ */ new Map();
      this.pipelines = [];
      this.pipelineCatalog = "idle";
      /** Required inputs (no default) of this vault's pipelines: `path` for ingest-folder. */
      this.pipelineNeeds = {};
      this.session = null;
      this.view = "chat";
      this.libraryButton = h("button", { class: "ghost lib-switch", title: "Switch library" }, "Library \u25BE");
      // This library's own Geo-Grapher, run by this Core (one library, one Geo service).
      this.geoButton = h(
        "button",
        {
          class: "ghost geo-open",
          title: "Open this library's graphs in Geo-Grapher",
          "aria-label": "Geo-Grapher",
          onclick: () => void this.openGeo()
        },
        h("span", { class: "geo-full" }, "Geo-Grapher"),
        h("span", { class: "geo-short", "aria-hidden": "true" }, "Graphs"),
        " \u2197"
      );
      this.geoStatusTimer = null;
      this.checkpointButton = h("button", { class: "ghost", title: "Decisions waiting for you" }, "Checkpoints \u25BE");
      // AR-F03: permission requests waiting for an answer, shown on the Chat tab from any view.
      this.waiting = /* @__PURE__ */ new Set();
      // Close controls: this library's Geo-Grapher, or the whole library
      // (its Core, which stops Geo-Grapher with it), each closed gracefully.
      // An icon so the header does not wrap on narrow hosts (the smoke run's 497 px pane).
      this.closeButton = h("button", {
        class: "ghost lib-close",
        title: "Close Geo-Grapher or this library",
        "aria-label": "Close Geo-Grapher or this library"
      }, "\u23FB");
      this.title = h("span", { class: "title" }, "Librarian");
      this.crumb = h("span", { class: "crumb" });
      this.live = h("span", { class: "live", role: "status", title: "Connection to the core" });
      this.chips = h("div", { class: "chips", "aria-label": "Queued actions" });
      // A run's full record, opened from its chip (M1a, W-WFR-01): the chip shows a summary, and dismissing
      // it no longer loses what the run did, what failed and why.
      this.runDialog = h("dialog", { class: "lib-dialog run-record", "aria-label": "Run record" });
      this.input = h("textarea", {
        id: this.ids.id("lib-msg"),
        class: "composer-text",
        "aria-label": "Message",
        placeholder: "Ask the librarian. Enter sends, Shift+Enter adds a line."
      });
      this.attachments = [];
      this.readyToSend = false;
      // initial state and replay cursor are installed
      this.sending = false;
      // a chat POST is in flight (MF-005)
      this.cancelling = /* @__PURE__ */ new Set();
      // workflow runs with a cancel requested (MF-006)
      this.savedPaneWidth = 0;
      // the person's split preference, px (MF-008)
      this.bodyObserver = null;
      this.stopping = false;
      // Stop was pressed; waiting for the Core's outcome
      this.attachRow = h("div", { class: "attach-row", hidden: true });
      this.msgBox = h("div", { class: "msg-box" });
      this.modeButton = h("button", { class: "tb" });
      this.modelButton = h("button", { class: "tb model-btn" });
      // The effort slider: how much work the person expects - helpers,
      // steps and time per reply, call budgets, how much is reviewed (effort.py).
      this.effortValue = h("span", { class: "effort-value" }, "4");
      this.effortInput = h("input", {
        type: "range",
        min: "1",
        max: "10",
        step: "1",
        value: "4",
        "aria-label": "Effort",
        "aria-valuetext": "4 of 10",
        title: "Effort 4 of 10 \u2014 drag to adjust depth and step budget"
      });
      this.effortControl = h("label", { class: "effort tb" }, "Effort ", this.effortInput, this.effortValue);
      this.batchNotice = h("div", { class: "notice", role: "status", hidden: true });
      this.notice = h("div", { class: "notice", role: "alert", hidden: true });
      this.paneOpen = true;
      this.stopEvents = null;
      this.onDocumentKey = (e) => {
        if (this.opts.host === "website" && e.altKey && e.shiftKey && !e.ctrlKey && !e.metaKey && !e.repeat && !e.isComposing && !e.defaultPrevented && !this.settings.dialog.open && e.target instanceof Element && (this.root.contains(e.target) || e.target === document.body && document.querySelectorAll(".librarian-root").length === 1) && !e.target.closest("input, textarea, select, [contenteditable], [role=textbox], dialog, [role=dialog]")) {
          const key = e.code.replace(/^(Key|Digit)/, "");
          const id = key && Object.keys(COMMANDS).find((id2) => preference("key." + id2) === key);
          if (id) {
            e.preventDefault();
            this.command(id);
            return;
          }
        }
        if (e.key !== "Escape") return;
        const open = this.popovers().filter((p) => p.open);
        if (!open.length) return;
        open.forEach((p) => {
          if (p !== this.models || !this.tile.cancelSlot()) p.show(false);
        });
        e.preventDefault();
        e.stopPropagation();
      };
      this.onDocumentClick = (e) => {
        const path = e.composedPath();
        for (const p of this.popovers()) {
          if (p.open && !path.includes(p.el) && !path.includes(p.button)) {
            if (p !== this.models || !this.tile.cancelSlot()) p.show(false);
          }
        }
      };
      /** Policy choices live here, not in a prose prompt.  A blocked operation
       * leaves its evidence and available, explicit choices in this small panel;
       * resolving one does not silently unblock unrelated work. */
      this.checkpointsChecking = false;
      this.api = new Api(opts);
      const openNote = (target) => void this.openDoc(target);
      reader.init(this.api, (message) => this.warn(message));
      this.chat = new Chat(this.api, {
        openNote,
        effectOf: (tool) => this.effects.get(tool) ?? "write",
        onSession: (s) => this.setSession(s),
        resend: (text, retry = false) => void this.sendText(text, "/api/chat", retry),
        newThread: () => void this.reset(),
        continueSession: () => void this.sendText("", "/api/chat/continue"),
        openModelPicker: () => {
          this.toggle(this.models);
          if (this.models.open) void this.tile.refresh();
        },
        rewind: (index) => void this.rewindMessage(index),
        branch: (index) => void this.branchMessage(index),
        openOffering: (id) => {
          this.staging.focusOffering(id);
          this.show("staging");
        }
      });
      this.staging = new Staging(
        this.api,
        openNote,
        () => this.session?.session ?? "",
        (session) => this.setSession(session),
        () => this.settings.open("models"),
        (event) => {
          if (event === "start" && preference("job-start") === "activity") {
            this.show("search");
            this.search.activity();
          }
          if (event === "finish" && preference("batch-notice") === "on") {
            this.batchNotice.hidden = false;
            clear(
              this.batchNotice,
              this.libraryName() + ": ingestion batch finished. ",
              h("button", { class: "ghost", onclick: () => {
                this.batchNotice.hidden = true;
                this.show("staging");
              } }, "View batch"),
              h("button", { class: "ghost", onclick: () => {
                this.batchNotice.hidden = true;
              } }, "Dismiss")
            );
          }
        },
        () => {
          const tiers = this.state.tiers ?? [], route = tiers[2] ?? tiers[1] ?? tiers[0];
          return "Library: " + this.libraryName() + ". " + (route ? "Chat small-task selection: " + route.provider + " / " + route.model + ". Individual steps can use other routes." : "No chat model selected.");
        },
        () => String(this.state.vault_path || this.state.vault || ""),
        (query) => {
          this.show("search");
          this.search.searchFor(query);
        },
        () => this.showPane(false),
        () => this.startWorkRequest()
      );
      this.search = new Search(
        this.api,
        openNote,
        (kind, id, status) => {
          this.show("staging", false);
          void this.staging.focusItem(kind, id, status);
        },
        (id) => {
          void this.attach(id);
        }
      );
      this.pane = new DocPane(
        this.api,
        this.chat.plan,
        () => String(this.state.vault ?? ""),
        () => this.showPane(false),
        (oldName, newName) => relinkChat(this.chat.log, oldName, newName, openNote),
        () => this.session?.project ?? "",
        () => this.session?.session ?? "",
        () => {
          if (!this.checkpoints.open) this.checkpointButton.click();
        },
        () => {
          this.show("staging");
        },
        () => {
          this.settings.open("methods");
        },
        () => this.startWorkRequest()
      );
      this.pane.onAskLines = (label, raw) => {
        this.insertIntoComposer(raw);
        this.addAttachment(label, raw);
        const pane = this.pane.el.getBoundingClientRect(), box = this.input.getBoundingClientRect();
        if (pane.width && box.width && pane.left < box.right && pane.right > box.left && pane.top < box.bottom && pane.bottom > box.top) this.showPane(false);
        this.input.focus();
      };
      this.opts = opts;
      this.settings = new Settings(
        this.api,
        () => this.state,
        () => this.refresh(),
        opts.manageKeys,
        (slot, label, current, role) => void this.chooseService(slot, label, current, role),
        opts.host === "obsidian",
        (id) => this.command(id),
        (base) => this.ids.id(base)
      );
      const settingsButton = h("button", {
        class: "ghost",
        title: "Settings",
        "aria-label": "Settings",
        onclick: () => this.settings.open()
      }, "Settings");
      this.modes = new Popover(this.ids.id("lib-modes"), "Modes", this.modeButton, "lib-modes");
      this.models = new Popover(this.ids.id("lib-models"), "Model", this.modelButton, "lib-models");
      const sessionsButton = h("button", { class: "ghost" }, "Sessions \u25BE");
      this.sessions = new Popover(this.ids.id("lib-sessions"), "Sessions", sessionsButton, "lib-sessions");
      this.libraries = new Popover(this.ids.id("lib-libraries"), "Libraries", this.libraryButton, "lib-libraries");
      this.checkpoints = new Popover(this.ids.id("lib-checkpoints"), "Checkpoints", this.checkpointButton, "lib-checkpoints");
      this.closeMenu = new Popover(this.ids.id("lib-close"), "Close", this.closeButton, "lib-close-menu");
      this.closeButton.onclick = () => {
        this.toggle(this.closeMenu);
        if (this.closeMenu.open) void this.renderClose();
      };
      this.libraryButton.onclick = () => {
        this.toggle(this.libraries);
        if (this.libraries.open) void renderLibraries(this.libraries, this.api, this.libraryName(), () => this.reloadLibrary());
      };
      this.tile = new ModelTile(
        this.models,
        this.api,
        () => this.state.tiers ?? [],
        () => Object.fromEntries((this.state.keys ?? []).map((k) => [k.provider, !!k.saved])),
        (tiers) => {
          this.state.tiers = tiers;
          this.tiersEpoch++;
        }
      );
      const attachButton = h("button", {
        class: "tb icon",
        title: "Attach a file, or link a note or folder",
        "aria-label": "Attach"
      }, "\u{1F4CE}");
      this.attachPop = new Popover(this.ids.id("lib-attach"), "Attach", attachButton, "lib-attach");
      this.attachPanel = new AttachPanel(
        this.attachPop,
        this.api,
        (text) => this.insertIntoComposer(text),
        (file, raw) => this.addAttachment(file.name, raw),
        {
          // The pane is the one place to navigate to a file: it opens on Browse with a hint.
          pickFile: () => {
            this.showPane(true);
            this.pane.pickFile(
              "Pick a file to add to the chat",
              (reference) => this.insertIntoComposer(reference)
            );
          },
          openRegistry: () => void this.openSkillRegistry(),
          folderChoices: async () => {
            try {
              const out = await this.api.get("/api/folders");
              const seen = /* @__PURE__ */ new Map();
              const remember3 = (raw) => {
                const norm = raw.split("\\").join("/").replace(/\/+$/, "");
                if (norm && !seen.has(norm.toLowerCase())) seen.set(norm.toLowerCase(), norm);
              };
              for (const c of out.cards ?? []) {
                const root2 = String(c.source_root ?? "").split("\\").join("/").replace(/\/+$/, "");
                if (root2) remember3(root2);
                if (root2 && c.path && c.path !== ".") remember3(`${root2}/${String(c.path).split("\\").join("/")}`);
              }
              return [...seen.values()].sort((a, b) => a.localeCompare(b));
            } catch {
              return [];
            }
          },
          addFolder: (path) => this.insertIntoComposer("`" + path + "`"),
          workflows: (rerender) => [
            this.pipelineCatalog === "idle" || this.pipelineCatalog === "loading" ? h(
              "p",
              { class: "dim", role: "status", "data-pipeline-catalog-status": "loading" },
              "Checking this library\u2019s pipelines\u2026"
            ) : null,
            this.pipelineCatalog === "failed" ? h(
              "p",
              { class: "error", role: "alert", "data-pipeline-catalog-status": "failed" },
              "Could not load this library\u2019s pipelines. Built-in workflows remain available.",
              h("button", { type: "button", class: "ghost", onclick: () => void this.loadPipelineCatalog() }, "Retry")
            ) : null,
            ...renderWorkflows(
              this.attachPop,
              this.api,
              this.state.queued_actions ?? [],
              this.pipelines,
              (msg) => this.warn(msg),
              { ...this.pipelineNeeds, ...this.state.queued_inputs ?? {} },
              this.ids.id("librarian-workflow"),
              this.libraryName() + " \xB7 " + (this.session?.session ?? "no active conversation"),
              rerender,
              () => this.chat.recentSnapshot()
            )
          ].filter((item) => item !== null)
        }
      );
      attachButton.onclick = () => {
        this.toggle(this.attachPop);
        if (this.attachPop.open) this.openAttachPanel();
      };
      this.modeButton.onclick = () => this.toggle(this.modes);
      this.modelButton.onclick = async () => {
        this.tile.endSlot();
        this.toggle(this.models);
        if (this.models.open) {
          await this.refresh();
          await this.tile.refresh();
        }
      };
      sessionsButton.onclick = () => {
        this.toggle(this.sessions);
        if (this.sessions.open) void renderSessions(
          this.sessions,
          this.api,
          (id) => this.attach(id),
          () => this.reset(),
          this.libraryName(),
          String(this.state.vault_path ?? "")
        );
      };
      this.checkpointButton.onclick = () => {
        this.toggle(this.checkpoints);
        if (this.checkpoints.open) {
          this.checkpointsChecking = true;
          this.renderCheckpoints();
          void this.refreshCheckpoints();
        }
      };
      const elsewhere = h("button", {
        class: "tb",
        title: opts.host === "obsidian" ? "Continue in the website" : "Open this vault in Obsidian",
        "aria-label": opts.host === "obsidian" ? "Continue in the website" : "Open this vault in Obsidian",
        onclick: opts.openElsewhere ?? (() => {
          window.location.href = `obsidian://open?vault=${encodeURIComponent(String(this.state.vault ?? ""))}`;
        })
      }, opts.host === "obsidian" ? "\u2197 Browser" : "\u2197 Obsidian");
      this.sendButton = h("button", { class: "send", onclick: () => this.state.busy ? this.stop() : this.send() }, "Send");
      this.paintSendButton();
      this.effortInput.oninput = () => {
        const level = this.effortInput.value;
        this.effortValue.textContent = level;
        this.effortInput.setAttribute("aria-valuetext", `${level} of 10`);
        this.effortInput.title = `Effort ${level} of 10`;
      };
      this.effortInput.onchange = async () => {
        try {
          const chosen = await this.api.post("/api/effort", { level: Number(this.effortInput.value) });
          this.state.effort = chosen;
          this.paintEffort();
        } catch (e) {
          this.paintEffort();
          this.warn(`Effort not changed: ${e.message}`);
        }
      };
      this.input.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey && !e.altKey && !e.isComposing && (e.ctrlKey || e.metaKey) === (preference("send") === "modified")) {
          e.preventDefault();
          if (!this.state.busy) void this.send();
        }
      });
      const chatView = h("div", { class: "chatview" }, this.chat.log, this.attachPop.el);
      this.views = { chat: chatView, staging: this.staging.el, search: this.search.el };
      const navButton = (v, label) => h("button", {
        role: "tab",
        onkeydown: (event) => {
          const e = event;
          const names = Object.keys(this.nav), index = names.indexOf(v);
          const next = e.key === "Home" ? 0 : e.key === "End" ? names.length - 1 : e.key === "ArrowRight" ? (index + 1) % names.length : e.key === "ArrowLeft" ? (index + names.length - 1) % names.length : -1;
          if (next >= 0) {
            e.preventDefault();
            this.show(names[next]);
            this.nav[names[next]].focus();
          }
        },
        onclick: () => this.show(v)
      }, label);
      this.nav = {
        chat: navButton("chat", "Chat"),
        staging: navButton("staging", "Staging"),
        search: navButton("search", "Search")
      };
      clear(this.msgBox, this.attachRow, this.input);
      const composer = h(
        "div",
        { class: "composer" },
        this.chips,
        this.msgBox,
        h("div", { class: "toolbar" }, attachButton, this.modeButton, this.modelButton, this.effortControl, elsewhere, this.sendButton),
        this.modes.el,
        this.models.el
      );
      this.paneButton = h("button", {
        class: "icon-btn",
        title: "Plan and notes beside the chat",
        "aria-label": "Show the document pane",
        onclick: () => this.showPane(!this.paneOpen)
      }, paneIcon());
      const resizer = h("div", {
        class: "lib-resizer",
        role: "separator",
        "aria-orientation": "vertical",
        tabindex: "0",
        "aria-label": "Document pane width",
        title: "Drag or use arrow keys to resize"
      });
      resizer.addEventListener("keydown", (e) => {
        const room = this.body.clientWidth - resizer.offsetWidth;
        const now = this.pane.el.getBoundingClientRect().width;
        const widths = { Home: 300, End: room - 360, ArrowLeft: now + 24, ArrowRight: now - 24 };
        if (!(e.key in widths)) return;
        e.preventDefault();
        this.savedPaneWidth = widths[e.key];
        this.savedPaneWidth = this.applyPaneWidth();
        remember2("pane-w", String(this.savedPaneWidth) + "px");
      });
      resizer.addEventListener("pointerdown", (e) => this.resize(e, resizer));
      this.body = h(
        "div",
        { class: "lib-body" },
        h("main", { class: "lib-main" }, this.notice, this.batchNotice, chatView, this.staging.el, this.search.el, composer),
        resizer,
        this.pane.el
      );
      clear(
        root,
        h(
          "div",
          { class: `lib-app host-${opts.host}` },
          h(
            "header",
            {},
            h(
              "div",
              { class: "header-left" },
              h("div", { class: "anchor" }, this.libraryButton, this.libraries.el),
              h("div", { class: "anchor" }, sessionsButton, this.sessions.el),
              h("div", { class: "anchor" }, this.checkpointButton, this.checkpoints.el),
              this.title,
              this.crumb
            ),
            h(
              "div",
              { class: "header-right" },
              h("nav", { role: "tablist", "aria-label": "Views" }, Object.values(this.nav)),
              settingsButton,
              h("button", { class: "ghost header-models-btn", onclick: () => this.settings.open("models") }, "Models"),
              this.live,
              this.geoButton,
              this.paneButton,
              h("div", { class: "anchor" }, this.closeButton, this.closeMenu.el)
            )
          ),
          this.body
        ),
        this.settings.dialog,
        this.runDialog
      );
      this.composer = composer;
      document.addEventListener("keydown", this.onDocumentKey);
      document.addEventListener("click", this.onDocumentClick);
      this.show("chat");
      this.savedPaneWidth = parseInt(recall("pane-w"), 10) || 0;
      this.applyPaneWidth();
      if (typeof ResizeObserver !== "undefined") {
        this.bodyObserver = new ResizeObserver(() => this.applyPaneWidth());
        this.bodyObserver.observe(this.body);
      }
      const saved = recall("pane");
      this.showPane(saved === "open");
      void this.openGuideOnFirstVisit(saved);
    }
    /** A new library carries "About the Librarian and how to use it" at its root. The first time
     *  this browser opens the library (and the pane has not been opened or closed on purpose), the
     *  pane opens on it, so the way in is on screen. Its links lead to the formal notes beside it.
     *  An older library has no such note: nothing opens. Obsidian shows notes itself, so it is left alone. */
    async openGuideOnFirstVisit(savedPane) {
      if (this.opts.openNote || savedPane || recall("guide-seen")) return;
      try {
        await this.api.get(`/api/file?path=${encodeURIComponent(GUIDE_NOTE + ".md")}`);
      } catch {
        return;
      }
      remember2("guide-seen", "1");
      this.showPane(true);
      await this.pane.open(GUIDE_NOTE);
    }
    popovers() {
      return [this.modes, this.models, this.sessions, this.libraries, this.checkpoints, this.attachPop, this.closeMenu];
    }
    // -- the document pane -------------------------------------------------------
    /** A [[link]]: in Obsidian the real note opens; elsewhere it opens beside the chat. */
    /** The skill registry: built by the Core on request, shown in the pane like a note. */
    async openSkillRegistry() {
      try {
        const page = await this.api.get("/api/skills");
        this.showPane(true);
        this.pane.showPage(String(page.title ?? "Skill registry"), String(page.markdown ?? ""));
      } catch (e) {
        this.warn(`The skill registry did not open: ${e.message}`);
      }
    }
    async openDoc(target) {
      if (this.opts.openNote) {
        try {
          const doc = await this.api.get(`/api/file?path=${encodeURIComponent(target)}`);
          this.opts.openNote(doc.name, doc.path);
          return;
        } catch {
        }
      }
      this.showPane(true);
      await this.pane.open(target);
    }
    showPane(on) {
      if (!on) this.pane.cancelPick();
      this.paneOpen = on;
      this.body.classList.toggle(cls("pane-open"), on);
      this.body.classList.toggle(cls("pane-closed"), !on);
      this.paneButton.setAttribute("aria-pressed", String(on));
      remember2("pane", on ? "open" : "closed");
    }
    /** Apply the saved split clamped to the current room; returns the width
     *  applied (0 when none is saved and the stylesheet's default applies). */
    applyPaneWidth() {
      const separator = this.body.querySelector(".lib-resizer");
      separator?.setAttribute("aria-valuemin", "300");
      separator?.setAttribute("aria-valuemax", String(Math.max(300, this.body.clientWidth - (separator.offsetWidth || 5) - 360)));
      if (!this.savedPaneWidth) {
        separator?.setAttribute("aria-valuenow", String(Math.round(this.pane.el.getBoundingClientRect().width)));
        return 0;
      }
      const handle = this.body.querySelector(".lib-resizer")?.offsetWidth ?? 0;
      const room = this.body.clientWidth - handle;
      const width = room > 0 ? Math.max(300, Math.min(this.savedPaneWidth, room - 360)) : this.savedPaneWidth;
      this.body.style.setProperty("--pane-w", `${Math.round(width)}px`);
      separator?.setAttribute("aria-valuenow", String(Math.round(width)));
      return Math.round(width);
    }
    resize(start, handle) {
      start.preventDefault();
      handle.focus();
      handle.setPointerCapture(start.pointerId);
      const rect = this.body.getBoundingClientRect();
      const move = (e) => {
        this.savedPaneWidth = Math.round(rect.right - e.clientX);
        this.applyPaneWidth();
      };
      const up = () => {
        handle.removeEventListener("pointermove", move);
        this.savedPaneWidth = this.applyPaneWidth();
        remember2("pane-w", `${this.savedPaneWidth}px`);
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up, { once: true });
    }
    async start() {
      try {
        const tools = await this.api.get("/api/tools");
        for (const t of tools.tools ?? []) this.effects.set(t.name, t.effect);
        await this.refresh();
      } catch (e) {
        this.warn(`The core did not answer: ${e.message}. Is \`resource-librarian app\` running?`);
        return;
      }
      let eventStreamOpened = false;
      let refreshWhenReconnected = false;
      this.stopEvents = this.api.events(this.state.event_stream, (event) => this.onEvent(event), (live) => {
        this.live.className = cls(`live ${live ? "on" : "off"}`);
        this.live.setAttribute("aria-label", live ? "Event stream connected" : "Event stream reconnecting");
        this.live.title = live ? "Event stream connected" : "Event stream reconnecting";
        this.live.textContent = live ? "\u25CF" : "\u25CB reconnecting";
        if (live) {
          if (eventStreamOpened || refreshWhenReconnected) void this.refresh();
          eventStreamOpened = true;
          refreshWhenReconnected = false;
        } else {
          refreshWhenReconnected = true;
        }
      });
      this.readyToSend = true;
      this.paintSendButton();
      this.input.focus();
    }
    async loadPipelineCatalog() {
      if (this.pipelineCatalog === "loading" || this.pipelineCatalog === "ready") return;
      this.pipelineCatalog = "loading";
      if (this.attachPop.open && this.attachPop.el.querySelector("[data-pipeline-catalog-status]"))
        this.attachPanel.render();
      try {
        const listed = await this.api.tool("list_workflows");
        const pipes = (listed.definitions ?? []).filter((d) => d.kind === "pipeline");
        this.pipelines = pipes.map((d) => d.name);
        this.pipelineNeeds = Object.fromEntries(pipes.map((d) => [d.name, Object.fromEntries(
          Object.entries(d.inputs ?? {}).filter(([, spec]) => !spec || !("default" in spec)).map(([key, spec]) => [key, { type: String(spec?.type ?? "string") }])
        )]));
        this.pipelineCatalog = "ready";
      } catch {
        this.pipelines = [];
        this.pipelineNeeds = {};
        this.pipelineCatalog = "failed";
      }
      if (this.attachPop.open && this.attachPop.el.querySelector("[data-pipeline-catalog-status]"))
        this.attachPanel.render();
    }
    openAttachPanel() {
      this.attachPanel.render();
      if (this.pipelineCatalog === "idle") void this.loadPipelineCatalog();
    }
    async refresh() {
      const epoch = this.tiersEpoch;
      const fresh = await this.api.get("/api/state");
      if (this.tiersEpoch !== epoch) fresh.tiers = this.state.tiers;
      this.state = fresh;
      this.staging.syncLibraryState();
      if (this.settings.dialog.open) this.settings.syncState();
      this.paintSendButton();
      this.libraryButton.textContent = `${this.libraryName()} \u25BE`;
      this.libraryButton.title = `Switch library - this is ${this.libraryName()} (${String(this.state.vault_path ?? "")})`;
      document.title = `${this.libraryName()} - Librarian`;
      this.setSession(this.state.session ?? null);
      if (!this.state.session) this.chat.restoreConversation(this.state.conversation ?? []);
      this.paintToolbar();
      this.paintChips();
      if (this.state.busy) this.chat.setWorking(true);
      for (const request of this.state.pending ?? []) this.chat.handle({ seq: 0, type: "permission_request", ...request });
      this.waiting = new Set((this.state.pending ?? []).map((r) => String(r.id)));
      this.paintWaiting();
      void this.paintGeoStatus();
    }
    /** The Chat tab says when a request waits for a person, so a call blocked in Chat is seen
     *  from Staging or Search (AR-F03). */
    paintWaiting() {
      const n = this.waiting.size, tab = this.nav.chat;
      clear(tab, "Chat", n ? h("span", { class: "badge waiting", "aria-hidden": "true" }, String(n)) : null);
      tab.setAttribute("aria-label", n ? `Chat, ${n} permission request${n === 1 ? "" : "s"} waiting` : "Chat");
      tab.title = n ? `${n} permission request${n === 1 ? " is" : "s are"} waiting for you in Chat` : "";
    }
    onEvent(event) {
      if (event.type === "resync_required") {
        void this.refresh().catch((error) => this.warn(error.message));
        return;
      }
      this.chat.handle(event);
      switch (event.type) {
        case "permission_request": {
          this.waiting.add(String(event.id));
          const rest = (this.state.pending ?? []).filter((r) => String(r.id) !== String(event.id));
          this.state.pending = [...rest, event];
          this.paintWaiting();
          this.paintToolbar();
          break;
        }
        case "permission_decided":
          this.waiting.delete(String(event.id));
          this.state.pending = (this.state.pending ?? []).filter((r) => String(r.id) !== String(event.id));
          this.paintWaiting();
          this.paintToolbar();
          break;
        case "mode_changed":
          this.state.mode = event.to;
          this.paintToolbar();
          break;
        case "tiers_changed":
          if (event.tiers) this.state.tiers = event.tiers;
          if (this.settings.dialog.open) this.settings.syncState();
          this.tiersEpoch++;
          this.paintToolbar();
          if (this.models.open) this.tile.render();
          break;
        case "turn_done":
        case "error":
          this.state.busy = false;
          this.stopping = false;
          this.paintSendButton();
          break;
        case "action_started":
        case "action_progress":
        case "action_done": {
          const actions = this.state.actions ?? [];
          const at = actions.findIndex((a) => a.id === event.id);
          const { type: _type, result: _result, at: _at, ...row } = event;
          if (at >= 0) actions[at] = row;
          else actions.push(row);
          this.state.actions = actions;
          this.paintChips();
          if (event.type === "action_done" && this.view === "staging") void this.staging.load();
          break;
        }
        case "action_dismissed":
          this.state.actions = (this.state.actions ?? []).filter((a) => a.id !== event.id);
          this.paintChips();
          break;
        case "work_changed":
        case "work_result":
        case "work_integrity":
        case "work_reconciled":
          this.pane.workChanged();
          this.staging.workChanged();
          break;
        case "person_acted":
          if (event.session) this.setSession(event.session);
          if (this.view === "staging") void this.staging.load();
          break;
        case "checkpoint_created":
        case "checkpoint_resolved":
          void this.refreshCheckpoints();
          break;
        case "route_health_changed":
        case "workflow_preflight":
          if (this.models.open) void this.tile.refresh();
          if (event.type === "route_health_changed") {
            const lead = (this.state.tiers ?? [])[0];
            const ev = event;
            if (lead && [lead.host_id, lead.provider, `preset-${lead.provider}`].includes(ev.host_id)) {
              this.state.lead_route_health = { host_id: ev.host_id, ...ev.health ?? {} };
              this.paintToolbar();
            }
          }
          break;
        case "library_switched":
          void this.reloadLibrary();
          break;
      }
    }
    /** Reload canonical state and reset transient view state after a library switch. */
    async reloadLibrary() {
      this.popovers().forEach((p) => p.show(false));
      if (this.settings.dialog.open) this.settings.dialog.close();
      this.chat.clearLog();
      this.session = null;
      this.waiting.clear();
      try {
        await this.refresh();
        if (this.view === "staging") void this.staging.load(true);
      } catch (e) {
        this.warn(`Could not refresh after library switch: ${e.message}`);
      }
    }
    // -- painting ------------------------------------------------------------
    paintEffort() {
      const e = this.state.effort;
      if (!e) return;
      this.effortInput.value = String(e.level);
      this.effortValue.textContent = String(e.level);
      const shortTip = `Level ${e.level} of 10 \u2014 up to ${e.turn_steps} steps, ${Math.round(e.turn_seconds / 60)} min per reply`;
      this.effortInput.setAttribute("aria-valuetext", shortTip);
      const fullTip = `Effort up to ${e.level} of 10 - the most work you allow. The librarian chooses less for a small request (one link, one file, a quick answer). At ${e.level}: Helpers at once: ${e.lead_agents} on the lead model, ${e.tier2_agents} on the notes model; small-task calls at once: ${e.tier3_agents}. Up to ${e.turn_steps} steps and ${Math.round(e.turn_seconds / 60)} min per reply; call budgets x${e.budget_scale}. Review: ${e.review_replies ? `offerings and up to ${e.review_claims} claims per reply` : e.review_offerings ? "offerings' claims" : "nothing automatic"}.`;
      this.effortControl.title = fullTip;
      this.effortInput.title = fullTip;
    }
    paintToolbar() {
      this.paintEffort();
      const mode = MODES.find(([v]) => v === this.state.mode);
      clear(this.modeButton, "Modes: ", h("strong", {}, mode ? mode[1].split(" ")[0] : "?"), " \u25BE");
      const tier = (this.state.tiers ?? [])[0];
      const health = this.state.lead_route_health ?? {};
      const broken = !!tier && health.status === "error" && (!health.model || health.model === tier.model);
      clear(this.modelButton, tier ? [
        h("span", { class: "badge" }, "1"),
        broken ? h("span", { class: "route-warning", "aria-label": "route problem" }, " \u26A0") : null,
        ` ${tier.model} \xB7 ${PROVIDERS[tier.provider] ?? tier.provider}`
      ] : "Choose models", " \u25BE");
      this.modelButton.title = broken ? `This model's route failed: ${health.detail ?? ""}` : tier ? `${tier.model} \xB7 ${PROVIDERS[tier.provider] ?? tier.provider}` : "Choose chat models";
      renderModes(this.modes, this.api, this.state.mode, (msg) => this.warn(msg), this.ids.id("librarian-mode"));
      const pendingPermissionsCount = Math.max(this.waiting.size, (this.state.pending ?? []).length);
      const pending = (this.state.pending_checkpoints ?? []).length + pendingPermissionsCount + (this.session?.questions ?? []).filter((q) => q.answer === null || q.answer === void 0).length;
      this.checkpointButton.textContent = pending ? `Checkpoints (${pending}) \u25BE` : "Checkpoints \u25BE";
      if (this.checkpoints.open) this.renderCheckpoints();
    }
    async refreshCheckpoints() {
      try {
        const out = await this.api.get("/api/checkpoints?pending=1");
        this.state.pending_checkpoints = out.checkpoints ?? [];
        this.checkpointsChecking = false;
        this.renderCheckpoints();
        this.paintToolbar();
      } catch (e) {
        this.checkpointsChecking = false;
        this.warn(e.message);
        if (this.checkpoints.open) this.renderCheckpoints();
      }
    }
    renderCheckpoints() {
      const rows = this.state.pending_checkpoints ?? [];
      const card = (row) => {
        const evidence = row.evidence && Object.keys(row.evidence).length ? h(
          "details",
          { class: "checkpoint-details" },
          h("summary", {}, "Details"),
          h("pre", { class: "checkpoint-evidence" }, JSON.stringify(row.evidence, null, 2))
        ) : null;
        const writeConflictHelp = row.type === "write_conflict" ? h(
          "p",
          { class: "checkpoint-help" },
          "Review the named note in its editor. Resolving this card records your decision only; it does not retry the blocked write. Repeat the original action after the editor is quiet."
        ) : null;
        const buttons = [];
        const resolve = async (choice) => {
          if (buttons.some((b) => b.disabled)) return;
          buttons.forEach((b) => {
            b.disabled = true;
          });
          try {
            await this.api.post("/api/checkpoints/resolve", { id: row.id, choice });
          } catch (e) {
            buttons.forEach((b) => {
              b.disabled = false;
            });
            this.warn(`Decision not recorded: ${e.message}`);
            return;
          }
          if (choice === "retry_after_review") this.warn(
            "Review recorded. The blocked write was not retried; repeat the original action after the editor is quiet."
          );
          await this.refreshCheckpoints();
        };
        return h(
          "section",
          { class: "checkpoint" },
          h("strong", {}, String(row.type ?? "Decision").replace(/_/g, " ")),
          // Every card names itself, so an agent and a person can be talking about the same one.
          h("small", { class: "dim" }, ` \xB7 ${String(row.id ?? "")}`),
          h("p", {}, String(row.scope ?? "")),
          evidence,
          writeConflictHelp,
          h("div", { class: "row2" }, ...(Array.isArray(row.choices) ? row.choices : []).map((choice) => (
            // The Core declares the safe default.  Array order is presentation
            // history, not an instruction to make an approval action primary.
            buttons[buttons.push(h(
              "button",
              {
                class: choice === row.default ? "primary" : "ghost",
                onclick: () => void resolve(choice)
              },
              choice === "retry_after_review" ? "Mark reviewed; retry manually" : choice.replace(/_/g, " ")
            )) - 1]
          )))
        );
      };
      const permissions = this.state.pending ?? [];
      const questions = (this.session?.questions ?? []).filter((q) => q.answer === null || q.answer === void 0);
      const blocking = [
        ...permissions.map((p) => h(
          "section",
          { class: "checkpoint blocking" },
          h("strong", {}, "Permission needed"),
          h("small", { class: "dim" }, ` \xB7 ${String(p.tool ?? "")}`),
          h("p", {}, `${String(p.tool ?? "A tool")} wants to ${String(p.action_label || (p.effect === "read" ? "run" : "write"))}.`),
          h(
            "div",
            { class: "row2" },
            h("button", { class: "primary", onclick: () => void this.api.post("/api/permission", { id: p.id, answer: "allow_once" }).then(() => this.refreshCheckpoints()) }, "Allow once"),
            h("button", { class: "ghost", onclick: () => void this.api.post("/api/permission", { id: p.id, answer: "deny" }).then(() => this.refreshCheckpoints()) }, "Deny")
          )
        )),
        ...questions.map((q) => h(
          "section",
          { class: "checkpoint blocking" },
          h("strong", {}, "The librarian is asking"),
          h("p", {}, String(q.question ?? q.text ?? "")),
          h("button", { class: "ghost", onclick: () => {
            this.toggle(this.checkpoints);
            this.show("chat");
          } }, "Answer in the chat")
        ))
      ];
      clear(
        this.checkpoints.el,
        h("h4", {}, "Decisions waiting for you"),
        blocking,
        rows.map(card),
        blocking.length || rows.length ? null : h("p", { class: "dim" }, this.checkpointsChecking ? "Checking for decisions\u2026" : "No decisions are waiting. Agents can continue work on other notes.")
      );
    }
    paintChips() {
      const actions = (this.state.actions ?? []).filter((a) => ["running", "paused", "finished", "failed"].includes(a.status));
      for (const id of [...this.cancelling]) {
        if (!actions.some((a) => a.id === id && a.status === "running")) this.cancelling.delete(id);
      }
      const post = async (a, verb, body) => {
        try {
          await this.api.post(`/api/actions/${a.id}/${verb}`, body);
        } catch (e) {
          this.warn(`${a.name}: ${e.message}`);
        }
      };
      const dismiss = (a) => h("button", {
        "aria-label": `Dismiss ${a.name}`,
        title: "Dismiss",
        onclick: () => void post(a, "dismiss")
      }, "\u2715");
      clear(this.chips, actions.map((a) => {
        if (a.status === "running") return h(
          "span",
          { class: "chip" },
          `${a.name} \xB7 ${a.steps} steps`,
          this.cancelling.has(a.id) ? h("button", { "aria-label": `Cancelling ${a.name}`, "aria-busy": "true", disabled: true }, "Cancelling\u2026") : h("button", { "aria-label": `Cancel ${a.name}`, onclick: async () => {
            this.cancelling.add(a.id);
            this.paintChips();
            try {
              await this.api.post(`/api/actions/${a.id}/cancel`);
            } catch (e) {
              this.cancelling.delete(a.id);
              this.paintChips();
              this.warn(`${a.name} was not cancelled: ${e.message}`);
            }
          } }, "\u2715")
        );
        if (a.status === "paused") {
          const scopeRequests = Array.isArray(a.scope_requests) ? a.scope_requests : [];
          if (scopeRequests.length) {
            const selects = /* @__PURE__ */ new Map();
            const submit = h("button", { class: "action-choice primary", disabled: true }, "Submit decisions");
            const updateReady = () => {
              submit.disabled = [...selects.values()].some((select) => !select.value);
            };
            const requestRows = scopeRequests.map((request) => {
              const step = String(request.step ?? "");
              const select = h(
                "select",
                { "aria-label": `Decision for step ${step}`, onchange: updateReady },
                h("option", { value: "" }, "Choose a decision"),
                h("option", { value: "approve_once" }, "Approve once"),
                h("option", { value: "decline" }, "Decline")
              );
              selects.set(step, select);
              const preview = String(request.argument_preview ?? "");
              const digest = String(request.scope_sha256 ?? "");
              return h(
                "section",
                { class: "scope-request" },
                h("strong", {}, `${String(request.action ?? "Action")} \xB7 ${String(request.effect ?? "")}`),
                h("small", { class: "dim" }, `Step ${step}`),
                h("pre", { class: "checkpoint-evidence" }, preview + (request.argument_preview_truncated ? "\n\u2026 (preview truncated)" : "")),
                h("small", { class: "dim" }, `Scope SHA-256: ${digest}`),
                select
              );
            });
            submit.onclick = async () => {
              if (submit.disabled) return;
              submit.disabled = true;
              selects.forEach((select) => {
                select.disabled = true;
              });
              const choices = Object.fromEntries([...selects].map(([step, select]) => [step, select.value]));
              try {
                await this.api.post(`/api/actions/${a.id}/resume`, { choices });
              } catch (e) {
                selects.forEach((select) => {
                  select.disabled = false;
                });
                updateReady();
                this.warn(`${a.name}: ${e.message}`);
              }
            };
            return h(
              "span",
              { class: "chip action-paused", role: "group", "aria-label": `${a.name} is paused` },
              `${a.name} \xB7 paused${a.reason ? `: ${a.reason}` : ""}`,
              h("div", { class: "scope-requests" }, requestRows),
              submit,
              dismiss(a)
            );
          }
          const options = Array.isArray(a.options) ? a.options : [];
          return h(
            "span",
            { class: "chip action-paused", role: "group", "aria-label": `${a.name} is paused` },
            `${a.name} \xB7 paused${a.reason ? `: ${a.reason}` : ""}`,
            a.question && options.length ? h("span", { class: "dim" }, ` ${a.question}`) : null,
            ...options.map((option) => h("button", {
              class: "action-choice",
              title: `Continue with "${option}" for this step`,
              onclick: () => void post(a, "resume", { choices: { [a.paused_step]: option } })
            }, option)),
            h("button", {
              class: "action-choice",
              title: "Continue: a routing model set since then decides",
              onclick: () => void post(a, "resume")
            }, "Resume"),
            dismiss(a)
          );
        }
        const summary = a.status === "failed" ? `failed${a.error ? `: ${humanizeRunError(a.error)}` : ""}` : `finished${actionOutputs(a.outputs)}`;
        const errors = Array.isArray(a.outputs?.errors) ? a.outputs.errors : [];
        const details = a.run ? h("button", {
          class: "action-choice",
          "aria-label": `Details of ${a.name}`,
          title: "Open this run's full record: each step, what it returned and why it stopped",
          onclick: () => void this.openRun(a)
        }, "Details") : null;
        return h(
          "span",
          {
            class: `chip action-${a.status}`,
            role: "status",
            title: [summary, ...errors.map((e) => `\u2022 ${e}`)].join("\n")
          },
          `${a.name} \xB7 ${summary}`,
          details,
          dismiss(a)
        );
      }));
    }
    /** The run's record as the Core keeps it (run_status), presented cleanly with interactive results
     *  and the full JSON trace folded behind a disclosure. */
    async openRun(a) {
      let record;
      try {
        record = await this.api.tool("run_status", { run_id: a.run });
      } catch (e) {
        this.warn(`${a.name}: the run record could not be read: ${e.message}`);
        return;
      }
      const outputs = record?.last?.outputs ?? record?.outputs ?? a.outputs ?? {};
      const results = Array.isArray(outputs.results) ? outputs.results : [];
      const runError = humanizeRunError(record?.error ?? record?.last?.error ?? a.error ?? "");
      const summaryText = a.status === "failed" ? runError || "This run stopped with an error." : `Completed${actionOutputs(outputs) || ""}.`;
      const resultList = results.length ? h(
        "div",
        {},
        h("h4", {}, `Suggested sources (${results.length})`),
        h("ul", { class: "run-record-results" }, results.map((r) => {
          const f = r?.fields ?? {};
          const name = String(r?.name ?? r?.title ?? r?.path ?? r?.id ?? "Source");
          const target = String(f.path ?? f.note ?? r?.path ?? r?.note ?? name);
          const virtualTopic = r?.kind === "topic" && !f.path && !f.note && !r?.path && !r?.note;
          return h(
            "li",
            {},
            virtualTopic ? h("strong", {}, `${name} (topic)`) : h("a", { class: "wl", href: "#", onclick: (e) => {
              e.preventDefault();
              this.runDialog.close();
              void this.openDoc(target);
            } }, name),
            r?.kind ? h("span", { class: "dim" }, ` \xB7 ${r.kind}${f.topic ? ` \xB7 ${f.topic}` : ""}`) : null,
            f.bottom_line || r?.bottom_line || f.excerpt || r?.why ? h("p", {}, String(f.bottom_line ?? r?.bottom_line ?? f.excerpt ?? r?.why ?? "")) : null
          );
        }))
      ) : null;
      const text = JSON.stringify(record, null, 2);
      clear(
        this.runDialog,
        h(
          "header",
          { class: "dlg-head" },
          h("strong", {}, `${a.name} \xB7 ${a.status}`),
          h("button", { type: "button", class: "ghost push", onclick: () => this.runDialog.close() }, "Close")
        ),
        h(
          "div",
          { class: "run-record-content" },
          h("p", { class: a.status === "failed" ? "warn run-record-summary" : "note run-record-summary" }, summaryText),
          outputs.draft && typeof outputs.draft === "string" ? h(
            "div",
            { class: "run-record-summary" },
            h("h4", {}, "Draft"),
            render(outputs.draft, (t) => {
              this.runDialog.close();
              void this.openDoc(t);
            })
          ) : null,
          resultList,
          h(
            "details",
            { class: "run-record-raw" },
            h("summary", {}, "Step trace & raw JSON"),
            h("pre", { class: "run-record-body" }, text.length > 2e4 ? `${text.slice(0, 2e4)}
\u2026` : text)
          )
        ),
        h(
          "footer",
          { class: "run-record-foot" },
          h("button", { type: "button", class: "ghost", onclick: () => this.runDialog.close() }, "Close")
        )
      );
      if (!this.runDialog.open) this.runDialog.showModal();
    }
    setSession(session) {
      if (session && this.session && session.session === this.session.session)
        session = { ...this.session, ...session };
      this.session = session;
      this.chat.renderPlan(session);
      this.paintToolbar();
      if (!session) {
        this.title.textContent = "";
        this.title.removeAttribute("title");
        this.crumb.textContent = "no thread";
        this.crumb.removeAttribute("title");
        return;
      }
      const heading = String(session.project || session.question || "");
      this.title.textContent = heading;
      if (heading) this.title.title = heading;
      else this.title.removeAttribute("title");
      const purposeMap = {
        apply: "Work",
        explore: "Explore",
        learn: "Learn",
        add_project: "New pursuit",
        start_pursuit: "Start pursuit",
        suggest: "Suggest",
        add_capability: "Capability",
        audited: "Audited"
      };
      const phaseMap = {
        frame: "Frame",
        need: "Need",
        search: "Search",
        judge: "Judge",
        synthesise: "Synthesise",
        check_out: "Wrap up",
        check_in: "Check in",
        find: "Finding sources",
        plan: "Plan",
        draft: "Draft",
        consolidate: "Consolidate",
        next: "Next steps"
      };
      const pLabel = purposeMap[String(session.purpose ?? "")] ?? String(session.purpose ?? "");
      const phLabel = phaseMap[String(session.phase ?? "")] ?? String(session.phase ?? "");
      const statusLabel2 = session.status && session.status !== "open" ? ` \xB7 ${session.status}` : "";
      const crumbText = `${pLabel}${phLabel ? ` \xB7 ${phLabel}` : ""}${statusLabel2}`;
      this.crumb.textContent = crumbText;
      this.crumb.title = `${crumbText}${session.session ? ` (${session.session})` : ""}`;
    }
    /** The open library by its own name: two libraries made by new-vault.ps1 share the
     *  folder name `.librarian-app`, so the folder cannot say which one this is. */
    libraryName() {
      return String(this.state.vault_name ?? this.state.vault ?? "Librarian");
    }
    command(id) {
      if (!(id in COMMANDS)) return;
      if (id === "settings") {
        this.settings.open();
        return;
      }
      this.settings.dialog.close();
      if (id === "search") {
        this.show("search");
        return;
      }
      if (id === "sessions" || id === "checkpoints") {
        const pop = id === "sessions" ? this.sessions : this.checkpoints;
        if (!pop.open) pop.button.click();
        return;
      }
      if (["staging", "approved", "resume", "retry", "stop"].includes(id)) {
        this.show("staging");
        if (id === "staging") this.staging.el.querySelector("button")?.focus();
        else void this.staging.focusBatch(id);
        return;
      }
      this.show("chat");
      if (id === "intake") {
        this.attachPop.button.click();
        this.warn("Attach a source file for this library, then ask the librarian to capture it for review in Staging.");
        return;
      }
      if (!this.attachPop.open) {
        this.toggle(this.attachPop);
        this.openAttachPanel();
      }
      const button = this.attachPop.el.querySelector(`[data-command="${id}"]`);
      if (button) {
        button.focus();
        button.scrollIntoView({ block: "nearest" });
      } else this.warn("This workflow is unavailable in " + this.libraryName() + ".");
    }
    show(view, refresh = true) {
      this.view = view;
      for (const [v, el] of Object.entries(this.views)) el.hidden = v !== view;
      for (const [v, b] of Object.entries(this.nav)) {
        b.setAttribute("aria-selected", String(v === view));
        b.tabIndex = v === view ? 0 : -1;
      }
      this.composer.hidden = view !== "chat";
      if (view === "staging" && refresh) void this.staging.load(true);
      if (view === "search") this.search.focus();
    }
    /** Start a properly specified work request through Librarian chat. The board's
     *  plus buttons are shortcuts to the existing ticket creation workflow. */
    startWorkRequest() {
      this.show("chat");
      this.insertIntoComposer("Please create a Librarian work ticket for:");
    }
    /** R17: Settings' "Choose…" for a service slot opens the model tile to pick one model
     *  for it; picking (or Cancel) returns to Settings. */
    async chooseService(slot, label, current, role) {
      await new Promise((resolve) => window.setTimeout(resolve, 0));
      const origin = this.view;
      this.show("chat");
      this.tile.startSlot(slot, label, () => {
        if (this.models.open) this.toggle(this.models);
        this.show(origin, false);
        this.settings.open("models");
      }, current?.model ? current : void 0, role);
      if (!this.models.open) this.toggle(this.models);
      await this.refresh();
      await this.tile.refresh();
    }
    toggle(pop) {
      const open = !pop.open;
      [this.modes, this.models, this.sessions, this.libraries, this.checkpoints, this.attachPop, this.closeMenu].forEach((p) => p.show(false));
      pop.show(open);
    }
    /** A file just attached: a chip above the composer, its icon standing for
     *  it, splitting the box in two - the reference itself already sits in the
     *  message text (`insertIntoComposer` put it there); removing the chip
     *  takes that same text back out. */
    addAttachment(label, raw) {
      this.attachments.push({ label, raw });
      this.renderAttachments();
    }
    removeAttachment(i) {
      const [gone] = this.attachments.splice(i, 1);
      if (gone) this.input.value = this.input.value.replace(`${gone.raw} `, "").replace(gone.raw, "");
      this.renderAttachments();
    }
    renderAttachments() {
      const has = this.attachments.length > 0;
      this.attachRow.hidden = !has;
      this.msgBox.classList.toggle(cls("has-attachments"), has);
      clear(this.attachRow, this.attachments.map((a, i) => h(
        "span",
        { class: "attach-chip" },
        fileIcon(),
        h("span", { class: "attach-name" }, a.label),
        h("button", {
          class: "attach-remove",
          "aria-label": `Remove ${a.label}`,
          onclick: () => this.removeAttachment(i)
        }, "\xD7")
      )));
    }
    insertIntoComposer(text) {
      const el = this.input;
      const start = el.selectionStart ?? el.value.length;
      const end = el.selectionEnd ?? el.value.length;
      const before = el.value.slice(0, start);
      const insertion = `${before && !/\s$/.test(before) ? " " : ""}${text} `;
      el.value = before + insertion + el.value.slice(end);
      const caret = start + insertion.length;
      el.focus();
      el.setSelectionRange(caret, caret);
    }
    applyGeoStatus(geo) {
      const raw = String(geo?.state ?? "");
      const state = String(geo?.plugin_state ?? (raw === "running" ? "healthy" : raw === "disabled" ? "absent" : "unavailable"));
      const states = {
        healthy: "Healthy",
        absent: "Absent",
        unavailable: "Unavailable",
        incompatible: "Incompatible",
        interrupted: "Interrupted"
      };
      const label = raw === "starting" ? "Starting" : states[state] ?? "Unavailable";
      this.geoButton.classList.toggle(cls("geo-error"), ["incompatible", "interrupted"].includes(state) || raw === "failed");
      this.geoButton.classList.toggle(cls("geo-disabled"), state === "absent");
      this.geoButton.dataset.pluginState = state;
      clear(
        this.geoButton,
        h("span", { class: "geo-full" }, `Geo-Grapher \xB7 ${label}`),
        h("span", { class: "geo-short", "aria-hidden": "true" }, `Graphs \xB7 ${label}`)
      );
      this.geoButton.title = String(geo?.contract_reason || geo?.error || `Geo-Grapher \xB7 ${label}`);
      this.geoButton.setAttribute("aria-label", `Geo-Grapher (${label})`);
    }
    async paintGeoStatus() {
      if (this.geoStatusTimer !== null) window.clearTimeout(this.geoStatusTimer);
      this.geoStatusTimer = null;
      try {
        const geo = await this.api.get("/api/geographer");
        this.applyGeoStatus(geo);
      } catch {
      } finally {
        this.geoStatusTimer = window.setTimeout(() => {
          this.geoStatusTimer = null;
          void this.paintGeoStatus();
        }, 2e3);
      }
    }
    /** The Close menu: this library's Geo-Grapher, then the library itself. */
    async renderClose() {
      const pop = this.closeMenu;
      const status = h("p", { class: "dim", role: "status" }, "");
      const body = h("div", { class: "close-body" });
      const geoSection = h(
        "div",
        {},
        h("h4", {}, "Geo-Grapher"),
        h("p", { class: "dim" }, "Checking Geo-Grapher\u2026")
      );
      const libraryButton = h(
        "button",
        { class: "ghost danger", onclick: () => void this.closeLibrary(false, status, body) },
        "Close this library"
      );
      clear(
        pop.el,
        geoSection,
        h("h4", {}, "This library"),
        h("p", { class: "dim" }, "Stops its Core gracefully: no new work is admitted, current work finishes or is listed for you first, then its Geo-Grapher and the vault lease are released."),
        libraryButton,
        body,
        status
      );
      let geo = {};
      try {
        geo = await this.api.get("/api/geographer");
        this.applyGeoStatus(geo);
      } catch {
        geo = { state: "unknown" };
      }
      if (!pop.open) return;
      const running = geo.state === "running" || geo.state === "starting";
      const geoButton = h("button", {
        class: "ghost",
        disabled: geo.state === "disabled" || geo.state === "unknown",
        onclick: async () => {
          status.textContent = running ? "Closing Geo-Grapher\u2026" : "Starting Geo-Grapher\u2026";
          try {
            await this.api.post(running ? "/api/geographer/stop" : "/api/geographer/start");
            status.textContent = running ? "Geo-Grapher is closed. The library keeps running." : "Geo-Grapher is starting.";
            window.setTimeout(() => {
              void this.paintGeoStatus();
              if (pop.open) void this.renderClose();
            }, 1200);
          } catch (e) {
            status.textContent = `Not done: ${e.message}`;
          }
        }
      }, running ? "Close Geo-Grapher" : "Start Geo-Grapher");
      clear(
        geoSection,
        h("h4", {}, "Geo-Grapher"),
        h("p", { class: "dim" }, geo.state === "disabled" ? "Not enabled for this library." : running ? "Running for this library." : geo.state === "failed" ? `Stopped with an error${geo.error ? `: ${geo.error}` : "."}` : "Closed."),
        geoButton
      );
    }
    /** Ask this library's Core to stop. Active work is shown first; only an explicit
     * second choice forces the stop (the Core records it as a forced engagement close). */
    async closeLibrary(force, status, body) {
      status.textContent = force ? "Stopping after the current step\u2026" : "Asking the library to stop\u2026";
      try {
        await this.api.post("/api/host/stop", { force });
        this.stopping = true;
        this.stopEvents?.();
        this.stopEvents = null;
        clear(this.root, h(
          "div",
          { class: "lib-closed", role: "status" },
          h("h2", {}, `${this.libraryName()} is closed`),
          h("p", {}, "Its Core and Geo-Grapher have stopped and the vault is released. You can close this tab, or start the library again from the Librarian Host.")
        ));
      } catch (e) {
        const err = e;
        if (err.status === 409) {
          const active = err.body?.active ?? {};
          const rows = Object.entries(active).filter(([, v]) => v && (!Array.isArray(v) || v.length));
          status.textContent = "";
          clear(
            body,
            h("p", { class: "warn" }, "This library has work in progress:"),
            h("ul", {}, rows.length ? rows.map(([k, v]) => h("li", {}, `${k.replace(/_/g, " ")}: ${Array.isArray(v) ? v.length : typeof v === "object" ? Object.keys(v).length : String(v)}`)) : h("li", {}, "a running action")),
            h("button", { class: "ghost danger", onclick: () => {
              if (window.confirm("Stop the library now? Work in progress is cancelled at its next safe point."))
                void this.closeLibrary(true, status, body);
            } }, "Stop anyway"),
            h("button", { class: "ghost", onclick: () => {
              clear(body);
              this.closeMenu.show(false);
            } }, "Keep it running")
          );
        } else if (!err.status) {
          this.stopping = true;
          this.stopEvents?.();
          this.stopEvents = null;
          clear(this.root, h(
            "div",
            { class: "lib-closed", role: "status" },
            h("h2", {}, `${this.libraryName()} is not running`),
            h("p", {}, "This page cannot reach its Core any more, so it has stopped. Start the library again from the Librarian Host or Obsidian, then open its new address.")
          ));
        } else if (err.status === 404) {
          status.textContent = "This Core was not started by the Librarian Host; stop it where it was started.";
        } else {
          status.textContent = `Not stopped: ${err.message}`;
        }
      }
    }
    async openGeo() {
      try {
        let geo = await this.api.get("/api/geographer");
        this.applyGeoStatus(geo);
        if (geo.state === "stopped" || geo.state === "failed") {
          geo = await this.api.post("/api/geographer/start");
          this.applyGeoStatus(geo);
          for (let i = 0; i < 40 && !geo.open_url && geo.state === "starting"; i++) {
            await new Promise((r) => window.setTimeout(r, 500));
            geo = await this.api.get("/api/geographer");
            this.applyGeoStatus(geo);
          }
        }
        if (geo.open_url) {
          window.open(geo.open_url, "_blank", "noopener");
          return;
        }
        if (geo.plugin_state === "incompatible") {
          this.warn(geo.contract_reason || "The installed Geo-Grapher runtime is incompatible with this Core.");
          return;
        }
        this.warn(geo.state === "disabled" || geo.plugin_state === "absent" ? "Geo-Grapher is not enabled for this library." : geo.state === "starting" ? "Geo-Grapher is still starting for this library; try again in a moment." : `Geo-Grapher is not running for this library${geo.error ? `: ${geo.error}` : "."}`);
      } catch (error) {
        this.warn(`Could not reach this library's Geo-Grapher: ${String(error)}`);
      }
    }
    warn(message) {
      this.notice.hidden = false;
      clear(this.notice, message, h("button", {
        class: "ghost push",
        "aria-label": "Dismiss",
        onclick: () => {
          this.notice.hidden = true;
        }
      }, "\u2715"));
    }
    // -- actions ---------------------------------------------------------------
    /** Send the composer's text. The draft stays until the server accepts it:
     *  a refusal or a lost connection keeps text and attachments. Success
     *  clears only what was sent, so anything typed while it was pending
     *  survives (MF-005, G01). */
    async send() {
      if (this.state.busy || this.sending) return;
      const raw = this.input.value;
      const text = raw.trim();
      if (!text) return;
      const sent = [...this.attachments];
      if (!await this.sendText(text)) return;
      if (this.input.value === raw) this.input.value = "";
      this.attachments = this.attachments.filter((a) => !sent.includes(a));
      this.renderAttachments();
    }
    /** The send path itself, shared by the composer and a message's Retry
     *  button - which resends the same text without touching the composer.
     *  One request at a time: a second press while one is pending sends
     *  nothing. True when the server accepted it. */
    async sendText(text, endpoint = "/api/chat", retry = false) {
      if (!this.readyToSend || !text && endpoint === "/api/chat" || this.sending) return false;
      this.sending = true;
      this.paintSendButton();
      try {
        await this.api.post(endpoint, endpoint === "/api/chat" ? { text, ...retry ? { retry: true } : {} } : {});
        this.state.busy = true;
        return true;
      } catch (e) {
        const message = e.message;
        this.warn(message.includes("tier 1") ? "Choose a chat model first: click Model, then a model (it becomes tier 1)." : message);
        return false;
      } finally {
        this.sending = false;
        this.paintSendButton();
      }
    }
    /** Stop the current reply. Only this button stops one; the reply is
     *  stopped when the Core says so (turn_done or error), not when the
     *  request is sent. */
    async stop() {
      if (!this.state.busy || this.stopping) return;
      this.stopping = true;
      this.paintSendButton();
      try {
        await this.api.post("/api/chat/cancel", {});
      } catch (e) {
        this.stopping = false;
        this.paintSendButton();
        this.warn(e.message);
      }
    }
    paintSendButton() {
      const busy = !!this.state.busy;
      this.sendButton.disabled = !this.readyToSend || this.sending || this.stopping;
      this.sendButton.setAttribute("aria-busy", String(this.sending || this.stopping));
      this.sendButton.textContent = this.stopping ? "Stopping\u2026" : busy ? "Stop" : "Send";
      this.sendButton.setAttribute("aria-label", this.stopping ? "Stopping reply" : busy ? "Stop reply" : "Send message");
      this.sendButton.title = this.stopping ? "Stopping the current reply" : busy ? "Stop the current reply" : "Send message";
    }
    async attach(id) {
      try {
        await this.api.post("/api/chat/attach", { session_id: id });
        this.show("chat");
      } catch (e) {
        this.warn(e.message);
      }
    }
    async rewindMessage(index) {
      const sessionId = this.session?.session;
      if (!sessionId) {
        try {
          const out = await this.api.post("/api/conversation/rewind", { to_index: index });
          if (out.error) {
            this.warn(String(out.detail ?? out.error));
            return;
          }
          this.chat.applyRewind(out.messages ?? [], Number(out.min_rewind_index ?? 0), false);
        } catch (e) {
          this.warn(e.message);
        }
        return;
      }
      try {
        const out = await this.api.tool("rewind_session", { to_index: index }, sessionId);
        if (out.error) {
          this.warn(String(out.detail ?? out.error));
          return;
        }
        this.chat.applyRewind(out.messages ?? [], Number(out.min_rewind_index ?? 0), true);
      } catch (e) {
        this.warn(e.message);
      }
    }
    /** Branching switches to the new thread straight away, the same way
     *  picking a thread from Sessions does - there is nothing else to show
     *  until it's the one open. */
    async branchMessage(index) {
      const sessionId = this.session?.session;
      if (!sessionId) return;
      try {
        const out = await this.api.tool("branch_session", { to_index: index }, sessionId);
        if (out.error) {
          this.warn(String(out.detail ?? out.error));
          return;
        }
        const newId = String(out.branched);
        await this.attach(newId);
        this.chat.notice(`Branched into new thread #${newId.slice(-6)} (${newId}) from message ${index + 1}.`);
      } catch (e) {
        this.warn(e.message);
      }
    }
    /** Put text into the message box (Obsidian: "Ask about this note"). */
    insert(text) {
      this.show("chat");
      const gap = this.input.value && !this.input.value.endsWith(" ") ? " " : "";
      this.input.value += gap + text;
      this.input.focus();
    }
    dispose() {
      this.stopEvents?.();
      this.stopEvents = null;
      this.bodyObserver?.disconnect();
      this.bodyObserver = null;
      this.settings.stopHealth();
      this.staging.dispose();
      this.pane.dispose();
      this.attachPanel.dispose();
      this.tile.dispose();
      this.popovers().forEach((p) => p.dispose());
      this.ids.release();
      document.removeEventListener("keydown", this.onDocumentKey);
      document.removeEventListener("click", this.onDocumentClick);
    }
    async reset() {
      try {
        await this.api.post("/api/chat/reset");
      } catch (e) {
        this.warn(e.message);
      }
    }
  };
  function paneIcon() {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", "16");
    svg.setAttribute("height", "16");
    svg.setAttribute("aria-hidden", "true");
    for (const [tag, attrs] of [
      ["rect", { x: "1.5", y: "2.5", width: "13", height: "11", rx: "2" }],
      ["line", { x1: "9", y1: "2.5", x2: "9", y2: "13.5" }]
    ]) {
      const el = document.createElementNS(ns, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
      el.setAttribute("fill", "none");
      el.setAttribute("stroke", "currentColor");
      el.setAttribute("stroke-width", "1.3");
      svg.append(el);
    }
    return svg;
  }
  function fileIcon() {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", "13");
    svg.setAttribute("height", "13");
    svg.setAttribute("aria-hidden", "true");
    for (const [tag, attrs] of [
      ["path", { d: "M3.5 1.8h6l3 3v8.7a.7.7 0 0 1-.7.7h-8.3a.7.7 0 0 1-.7-.7V2.5a.7.7 0 0 1 .7-.7Z" }],
      ["path", { d: "M9.5 1.8v2.6a.7.7 0 0 0 .7.7h2.3" }]
    ]) {
      const el = document.createElementNS(ns, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
      el.setAttribute("fill", "none");
      el.setAttribute("stroke", "currentColor");
      el.setAttribute("stroke-width", "1.2");
      el.setAttribute("stroke-linejoin", "round");
      svg.append(el);
    }
    return svg;
  }
  function remember2(key, value) {
    try {
      localStorage.setItem(`librarian:${key}`, value);
    } catch {
    }
  }
  var GUIDE_NOTE = "About the Librarian and how to use it";
  function recall(key) {
    try {
      return localStorage.getItem(`librarian:${key}`) ?? "";
    } catch {
      return "";
    }
  }
  function mount(root, opts) {
    root.classList.add(cls("librarian-root"), cls(`host-${opts.host}`));
    const app = new App(root, opts);
    void app.start();
    return { command: (id) => app.command(id), insert: (text) => app.insert(text), dispose: () => app.dispose() };
  }
  var auto = typeof document !== "undefined" ? document.getElementById("librarian-root") : null;
  if (auto) {
    const token2 = $(document, "meta[name=librarian-token]")?.content ?? "";
    mount(auto, { base: "", token: token2, host: "website" });
  }
  return __toCommonJS(main_exports);
})();
