// The composer's paperclip: one menu for everything a person brings to the librarian.
//   - attach a file from this computer (it lands in Inbox/, where a person would otherwise drop
//     it by hand; its path goes into the message),
//   - link a note or folder already in the library (the library opens in the pane beside the
//     chat, with a hint, and a click on a file adds it to the message: there is one place to
//     navigate, not two),
//   - open the skill registry (skills, "/" commands and the docs of installed plugins),
//   - run a workflow (the fixed jobs a person starts: starting one is the permission for its steps).
// A reference lands in the message so the librarian knows what it is for: a plain path in
// backticks for a folder or a fresh attachment, a [[wikilink]] for a note that exists.

import type { Api } from "./api";
import type { Popover } from "./panels";
import { clear, h } from "./dom";

/** A path as Explorer gives it: "Copy as path" wraps it in quotes; a trailing slash means nothing. */
export function cleanPath(raw: string): string {
  return raw.trim().replace(/^["'`]+|["'`]+$/g, "").trim().replace(/[\\/]+$/, "");
}

/** A "Browse…" button: the Core shows this computer's own folder dialog and returns the path chosen
 *  (a browser cannot). It fills `input`; when no dialog can be shown, `status` says to paste a path. */
export function browseButton(api: Api, input: HTMLInputElement, status: HTMLElement,
                             title = "Choose a folder"): HTMLButtonElement {
  const button = h("button", { type: "button", class: "ghost", onclick: async () => {
    button.disabled = true; status.textContent = "Waiting for the folder dialog…";
    try {
      const out = await api.post("/api/pick-folder", { title });
      if (out.path) { input.value = String(out.path); status.textContent = ""; input.dispatchEvent(new Event("change")); }
      else status.textContent = out.unavailable ? String(out.unavailable) : "";
    } catch (e) { status.textContent = (e as Error).message; }
    finally { button.disabled = false; }
  } }, "Browse…") as HTMLButtonElement;
  return button;
}

export interface AttachHooks {
  /** Open the library in the pane to pick one file for the chat. */
  pickFile(): void;
  /** Open the skill registry in the pane. */
  openRegistry(): void;
  /** Folders the library already knows (attached roots and their subfolders), to suggest. */
  folderChoices?(): Promise<string[]>;
  /** Put a folder's full path into the message. */
  addFolder?(path: string): void;
  /** The workflow section, built from the Core's current list; `rerender` returns to this menu. */
  workflows(rerender: () => void): HTMLElement[];
}

export class AttachPanel {
  private status = h("p", { class: "dim" });
  private fileInput = h("input", { type: "file", hidden: true,
    "aria-label": "Choose a file to attach" }) as HTMLInputElement;

  constructor(private pop: Popover, private api: Api, private insert: (text: string) => void,
              private onFileAttached: (file: { name: string }, raw: string) => void = () => {},
              private hooks: AttachHooks = { pickFile() {}, openRegistry() {}, workflows: () => [] }) {
    this.fileInput.addEventListener("change", () => void this.chosen());
    document.body.append(this.fileInput);
  }

  /** MF-008: the hidden picker lives on <body>; a remount must not leave it. */
  dispose(): void { this.fileInput.remove(); }

  /** Called each time the popover opens. */
  render(): void { this.paint(); }

  private async chosen(): Promise<void> {
    const file = this.fileInput.files?.[0];
    this.fileInput.value = "";
    if (!file) return;
    clear(this.status, `Attaching ${file.name}…`);
    try {
      const out = await this.api.attach(file);
      const raw = `\`${out.path}\``;
      this.insert(raw);
      this.onFileAttached(file, raw);
      clear(this.status, "");
    } catch (e) {
      clear(this.status, h("span", { class: "error" }, `Could not attach ${file.name}: ${(e as Error).message}`));
    }
  }

  private item(label: string, hint: string, action: () => void): HTMLElement {
    return h("button", { class: "menuitem", role: "menuitem", onclick: action },
      label, hint ? h("small", {}, hint) : null);
  }

  /** A path field: paste from Explorer, or choose a folder the library already has attached. */
  private async folderForm(): Promise<void> {
    const known = this.hooks.folderChoices ? await this.hooks.folderChoices() : [];
    const list = h("datalist", { id: "lib-folder-choices" }, known.map((p) => h("option", { value: p })));
    const input = h("input", { type: "text", list: "lib-folder-choices", class: "f",
      "aria-label": "Folder path", placeholder: "Full folder path, e.g. C:/Users/you/Documents/Research" }) as HTMLInputElement;
    const warnRow = h("div", { class: "row2", hidden: true });
    let warnedPath = "";
    clear(this.status);
    const insertAndClose = (path: string) => {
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
            clear(this.status, h("span", { class: "warn" },
              `Folder not found on this computer: ${path}. Check for typos, or add it anyway.`));
            warnRow.hidden = false;
            clear(warnRow, h("button", { class: "ghost", type: "button",
              onclick: () => insertAndClose(path) }, "Add anyway"));
            input.focus();
            return;
          }
        } catch { /* older Core or check unavailable: proceed with insertion */ }
      }
      insertAndClose(path);
    };
    input.addEventListener("input", () => { warnedPath = ""; warnRow.hidden = true; clear(this.status); });
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); void add(); } });
    clear(this.pop.el, h("h4", {}, "Add a folder"),
      h("p", { class: "note" }, "Browse opens this computer's folder dialog. Or paste a path from Explorer (Shift+right-click, Copy as path)."),
      input, list, browseButton(this.api, input, this.status, "Choose a folder to add to the message"),
      this.status, warnRow,
      h("div", { class: "row2" }, h("button", { class: "primary", onclick: () => void add() }, "Add to message"),
        h("button", { class: "ghost", onclick: () => { clear(this.status); this.paint(); } }, "Back")));
    input.focus();
  }

  private paint(): void {
    clear(this.pop.el,
      this.item("📎 Attach a file from this computer", "Copies it into this library's Inbox and adds its path to your message.",
        () => { this.pop.show(false); this.fileInput.click(); }),
      this.item("🔗 Link a note or folder from the library", "Opens the library beside the chat: pick a file to add to the chat.",
        () => { this.pop.show(false); this.hooks.pickFile(); }),
      this.item("📁 Add a folder by its path", "Paste a path from Explorer (Copy as path) or pick one the library knows.",
        () => this.folderForm()),
      this.status,
      this.item("Open skill registry", "Skills, “/” commands and where to read about installed plugins.",
        () => { this.pop.show(false); this.hooks.openRegistry(); }),
      ...this.hooks.workflows(() => this.paint()));
  }
}
