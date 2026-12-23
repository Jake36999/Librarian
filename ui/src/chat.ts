// The conversation and the plan beside it. Tool activity reads as one rail of
// past-tense lines; writes are marked; a permission request is a card in the
// conversation, answered in place; a failure says what failed.

import type { Api, Event } from "./api";
import { clear, h, cls, sel } from "./dom";
import { link, render } from "./markdown";
import { reader, speakerIcon } from "./speech";

export type Session = Record<string, any> | null;

export interface ChatHooks {
  openNote(name: string): void;
  effectOf(tool: string): string;
  onSession(session: Session): void;
  resend(text: string, retry?: boolean): void;
  rewind(index: number): void;
  branch(index: number): void;
  continueSession(): void;
  /** Opens the existing model picker; it never changes a route on its own. */
  openModelPicker?(): void;
  /** Starts a fresh conversation; a halted audit history is left as it is. */
  newThread?(): void;
  /** Staging -> Offerings, opened at one staged draft. */
  openOffering?(id: string): void;
}

/** The staged offering a promotion question is about, from the path the question
 *  names (`promote_offering` asks "Promote the offering ... (path)?"). */
function offeringAsked(q: Record<string, any>): string {
  if (q.kind !== "confirm") return "";
  const named = /staging\/offerings\/([^\s()]+)\.md/.exec(String(q.question ?? ""));
  return named ? named[1] : "";
}

/** Small line icons, drawn rather than emoji, so they match the theme. */
function icon(paths: readonly (readonly [string, Record<string, string>])[]): SVGElement {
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
const copyIcon = (): SVGElement => icon([
  ["rect", { x: "3", y: "4.5", width: "8", height: "9.5", rx: "1.3" }],
  ["path", { d: "M6 4.5V3a1.3 1.3 0 0 1 1.3-1.3H12A1.3 1.3 0 0 1 13.3 3v8A1.3 1.3 0 0 1 12 12.3h-1" }]]);
const retryIcon = (): SVGElement => icon([
  ["path", { d: "M3 8a5 5 0 1 1 1.7 3.75" }], ["path", { d: "M3 11.8V8.1h3.7" }]]);
const rewindIcon = (): SVGElement => icon([
  ["path", { d: "M8.5 3 3.3 8l5.2 5" }], ["path", { d: "M13 3v10" }]]);
const branchIcon = (): SVGElement => icon([
  ["circle", { cx: "3.6", cy: "3.6", r: "1.5" }], ["circle", { cx: "3.6", cy: "12.4", r: "1.5" }],
  ["circle", { cx: "12.4", cy: "8", r: "1.5" }],
  ["path", { d: "M5 4.3 10.8 7.5" }], ["path", { d: "M5 11.7 10.8 8.5" }]]);

const PHASE_LABEL: Record<string, string> = {
  frame: "Frame", ingest: "Ingest", map: "Map", need: "Need", search: "Search",
  judge: "Judge", synthesise: "Synthesise", check_out: "Wrap up", check_in: "Check in",
  find: "Find sources", plan: "Plan", draft: "Draft", consolidate: "Consolidate", next: "Next steps",
};

function humanizePlanText(raw: string): string {
  const text = raw.trim();
  if (!text) return "";
  return text
    .replace(/update_plan\(\s*fields\s*=\s*\{[^}]*\}\s*\)/gi, "Update the session plan")
    .replace(/update_plan\(\s*\.\.\.\s*\)/gi, "Update the session plan")
    .replace(/\badvance to ([a-z_]+)/gi, (_, p) => `Move to ${PHASE_LABEL[p] ?? p.replace(/_/g, " ")}`)
    .replace(/\b([a-z_]+) is complete:/gi, (_, p) => `${PHASE_LABEL[p] ?? p.replace(/_/g, " ")} is complete:`)
    .replace(/\boffering:[^/\s]+\/claim:(\d+)/gi, "Offering claim $1");
}

/** The Core classifies route failures before they reach the UI.  Keep the
 * fallback for an older Core during an adapter upgrade, but never turn a
 * local socket-policy failure into a statement about a model's quality. */
function providerFailureCopy(event: Event): { heading: string; advice: string } {
  const category = String(event.failure_category ?? "");
  switch (category) {
    case "local_environment":
      return { heading: "The Core could not make its local network connection",
        advice: "This is a Windows or local security-environment issue, not a model-quality result. Check Host status or local network policy, then retry." };
    case "credentials":
      return { heading: "The selected route rejected its credentials",
        advice: "Check the key and host under Settings → Providers & keys, then retry." };
    case "route_configuration":
      return { heading: "The selected route needs attention",
        advice: "Check the host, exact model, and qualification status in the Model Tile, then retry." };
    case "provider_rate_limited":
      return { heading: "The provider or host is rate limited",
        advice: "Nothing was switched. Retry shortly, or choose another route yourself." };
    case "provider_transient":
      return { heading: "The provider is temporarily unavailable",
        advice: "Nothing was switched. Retry shortly, or choose another route yourself." };
    case "provider_transport":
      return { heading: "The Core could not reach the selected host",
        advice: "Check the host URL and network access; this does not assess model quality." };
    case "provider_rejected":
      return { heading: "The provider rejected this request",
        advice: "Check the selected host and model under Settings → Providers & keys, then retry." };
    default: {
      const slow = /did not answer within|busy|HTTP (429|50[234])/.test(String(event.error));
      return { heading: "The selected route could not answer",
        advice: slow
          ? "Nothing was switched. Retry in a moment, or choose a faster model for slot 1 yourself."
          : "Check the key and the model under Settings → Providers & keys, then retry." };
    }
  }
}

export class Chat {
  readonly log = h("div", { class: "log", "aria-live": "polite", role: "log" });
  readonly plan = h("aside", { class: "plan", "aria-label": "Plan" });
  private rail = new Map<string, HTMLElement[]>();     // tool -> lines waiting for a result
  private cards = new Map<string, HTMLElement>();      // permission request id -> card
  private pendingPermissions = new Set<string>();
  private pendingQuestions = new Set<string>();
  private turnActive = false;
  private working: HTMLElement | null = null;
  private outcomeCard: HTMLElement | null = null;
  private lastUserText = "";                           // for Retry, after a failed turn

  constructor(private api: Api, private hooks: ChatHooks) {
    this.empty();
  }

  private empty(): void {
    clear(this.log, h("div", { class: "hint" },
      "Ask the librarian. It opens a session for anything longer than one search, and the plan ",
      "on the right shows where the thread is."));
  }

  private scroll(): void {
    this.log.scrollTop = this.log.scrollHeight;
  }

  private append(el: HTMLElement): void {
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
  private bubble(role: "user" | "assistant", text: string,
                 opts: { canRetry?: boolean; index?: number; minRewind?: number; canBranch?: boolean } = {}
                ): HTMLElement {
    const body = role === "user" ? h("div", { class: "msg user" }, text)
      : h("div", { class: "msg" }, render(text, this.hooks.openNote, { breaks: true }));
    const copyBtn = h("button", {
      class: "icon-btn", title: "Copy", "aria-label": "Copy message",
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
        }).catch(() => undefined);
      },
    }, copyIcon());
    const actions = [copyBtn];
    if (role === "assistant") {
      // Text to speech, mode A: read this reply aloud (slot 5); again to stop.
      const speak: HTMLElement = h("button", {
        class: "icon-btn speak", title: "Read aloud", "aria-label": "Read aloud",
        onclick: () => void reader.toggle({ text }, speak),
      }, speakerIcon());
      actions.push(speak);
    }
    if (opts.canRetry) {
      actions.push(h("button", {
        class: "icon-btn", title: "Retry: send this again", "aria-label": "Retry",
        onclick: () => this.hooks.resend(text, true),
      }, retryIcon()));
    }
    if (opts.index !== undefined) {
      const canRewind = opts.index >= (opts.minRewind ?? 0);
      actions.push(h("button", {
        class: "icon-btn", disabled: !canRewind,
        title: canRewind ? "Rewind to here: removes this message and everything after it"
          : "Can't rewind here: something after this message already wrote to the library",
        "aria-label": "Rewind to here",
        onclick: () => {
          if (canRewind && confirm("Remove this message and everything after it? "
            + "This can't be undone.")) this.hooks.rewind(opts.index!);
        },
      }, rewindIcon()));
      // Show Branch only when a session thread is attached (no-session chats cannot branch)
      if (opts.canBranch) {
        actions.push(h("button", {
          class: "icon-btn", title: "Branch: start a new thread from here",
          "aria-label": "Branch from here", onclick: () => this.hooks.branch(opts.index!),
        }, branchIcon()));
      }
    }
    return h("div", { class: `msg-wrap${role === "user" ? " user" : ""}` }, body,
      h("div", { class: "msg-actions" }, actions));
  }

  /** Clear the chat pane in place when switching libraries without reloading the host window. */
  clearLog(): void {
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
  notice(text: string): void {
    this.append(h("div", { class: "tool", role: "status" }, text));
  }

  /** Bounded plain-text snapshot of recent conversation messages for review-conversation. */
  recentSnapshot(maxChars = 1200): string {
    const parts = Array.from(this.log.querySelectorAll<HTMLElement>(sel(".msg")))
      .slice(-6)
      .map((el) => (el.textContent ?? "").trim())
      .filter(Boolean);
    const joined = parts.join("\n\n");
    if (joined.length <= maxChars) return joined;
    const slice = joined.slice(-maxChars);
    const boundary = slice.replace(/^\S+\s+/, "").trim();
    return boundary ? `… ${boundary}` : slice.trim();
  }

  /** After a successful rewind: the thread stays the same one, just shorter. */
  applyRewind(messages: { role: string; text: string }[], minRewind: number, canBranch = true): void {
    this.replay(messages, minRewind, canBranch);
  }

  /** Reopening a thread: render what was actually said, in order, before the
   *  live stream picks up - the log itself, not the `handle()` event path
   *  (that path also flips `working`/rail state meant for a turn in progress). */
  private replay(messages: { role: string; text: string }[], minRewind = 0, canBranch = true): void {
    // Clearing the log detaches the "working" line and every card: forget them, so the next
    // append does not insert before a node that is no longer in the log (stress F-04), and a
    // question that has the same number in the next thread (q1) is not taken as already shown (F-05).
    const wasWorking = this.working !== null;
    this.working = null;
    this.cards.clear();
    clear(this.log);
    messages.forEach((m, i) => {
      const dangling = m.role === "user" && i === messages.length - 1;   // never answered
      this.log.append(this.bubble(m.role === "user" ? "user" : "assistant", String(m.text ?? ""),
        { canRetry: dangling, index: i, minRewind, canBranch }));
      if (dangling) this.lastUserText = String(m.text ?? "");
    });
    if (!messages.length) this.empty();
    if (wasWorking) this.setWorking(true);            // a turn still running keeps its indicator
    this.scroll();
  }

  /** Question numbers start again in every thread, so a card is keyed by its thread too. */
  private questionKey(sessionId: string, id: string): string {
    return `q:${sessionId}:${id}`;
  }

  /** A chat with no session (a plain question, an ingest talk) comes back after a reload: shown only when
   *  the log is still empty, so a live conversation is never overwritten. */
  restoreConversation(messages: { role: string; text: string }[]): void {
    if (!messages.length || this.log.querySelector(".lib-msg-wrap, .lib-msg")) return;
    this.replay(messages, 0, false);
  }

  setWorking(on: boolean): void {
    this.turnActive = on;
    this.syncWorkingIndicator();
  }

  private syncWorkingIndicator(): void {
    const shouldShow = this.turnActive && this.pendingPermissions.size === 0 && this.pendingQuestions.size === 0;
    if (shouldShow && !this.working) {
      this.working = h("div", { class: "working" }, "The librarian is working…");
      this.log.append(this.working);
      this.scroll();
    } else if (!shouldShow && this.working) {
      this.working.remove();
      this.working = null;
    }
  }

  private uncertainRun(run: Record<string, any>): HTMLElement | null {
    const paused = run.last ?? run;
    const step = paused.step ?? paused.at;
    if (run.status !== "paused" || paused.reason !== "outcome_unknown" || !run.run || !step) return null;
    const card = h("section", {class:"warn"});
    const actions = h("div", {class:"row2"});
    const status = h("p", {role:"status"});
    const resolve = async (choice: string) => {
      actions.querySelectorAll("button").forEach(button => { button.disabled = true; });
      try {
        const current = await this.api.tool("run_status", {run_id:run.run});
        if (current.status !== "paused" || current.last?.step !== step ||
            current.last.reason !== "outcome_unknown" || !current.last.options?.includes(choice)) {
          status.textContent = "The run has changed. Inspect its current status.";
          return;
        }
        const result = await this.api.tool("run_resume", {run_id:run.run, choices:{[step]:choice}});
        if (result.error) throw new Error(String(result.detail ?? result.error));
        status.textContent = `Run ${run.run}: ${result.status}.`;
        const next = this.uncertainRun(result);
        if (next) card.append(next);
      } catch (e) {
        status.textContent = `Check the run status before trying again. ${(e as Error).message}`;
      }
    };
    for (const [value,label] of [["applied","Record step as already applied"],["retry","Send this step again"]]) {
      if (paused.options?.includes(value)) actions.append(h("button", {class:"ghost", onclick:()=>void resolve(value)},label));
    }
    card.append(h("strong", {}, "Step outcome unknown"), h("p", {}, `Run ${run.run} · Step ${step}. ${paused.detail}`),
      h("p", {}, "Check the destination before deciding. Sending the step again can repeat its effect."), actions, status);
    return card;
  }

  /** A macro waiting for approval showed only a status line in the
   * chat. The person answers it here with the checkpoint's own choices, through the same
   * /api/checkpoints/resolve the Checkpoints menu uses; the Core declares the safe default. */
  private checkpointCard(result: Record<string, any>): HTMLElement {
    const checkpoint = result.checkpoint ?? {};
    const card = h("section", {class: "warn checkpoint-inline"},
      h("strong", {}, "Waiting for your approval"),
      h("small", {class: "dim"}, ` · ${String(checkpoint.id ?? "")}`),
      h("p", {}, String(result.detail ?? checkpoint.scope ?? "")));
    const actions = h("div", {class: "row2"});
    const status = h("p", {role: "status"});
    const buttons: HTMLButtonElement[] = [];
    const resolve = async (choice: string) => {
      if (buttons.some(b => b.disabled)) return;
      buttons.forEach(b => { b.disabled = true; });
      try {
        await this.api.post("/api/checkpoints/resolve", {id: checkpoint.id, choice});
        status.textContent = choice === "approve"
          ? "Approved. Ask the librarian to continue, or it carries on at its next step."
          : "Cancelled. The macro will not run.";
      } catch (e) {
        status.textContent = `Could not record that: ${(e as Error).message}`;
        buttons.forEach(b => { b.disabled = false; });
      }
    };
    const choices: string[] = Array.isArray(checkpoint.choices) ? checkpoint.choices : ["approve", "cancel"];
    for (const choice of choices) {
      buttons.push(h("button", {class: choice === checkpoint.default ? "primary" : "ghost",
        onclick: () => void resolve(choice)}, choice === "approve" ? "Approve" : choice === "cancel" ? "Cancel"
          : choice.replace(/_/g, " ")) as HTMLButtonElement);
    }
    actions.append(...buttons);
    card.append(actions, status);
    return card;
  }

  /** A macro step whose outcome is unknown. A person checks the destination, then
   * answers by the run's recovery handle (its checkpoint and step); Core resumes with
   * the inputs the run's log recorded. The run is looked at again first, so a card that
   * is stale (another tab answered, or a reconnect replayed it) changes nothing. */
  private uncertainMacro(result: Record<string, any>): HTMLElement {
    const action = result.next_action ?? {};
    const handle = result.recovery;
    const card = h("section", {class:"warn"}, h("strong", {}, "Macro step outcome unknown"),
      h("p", {}, `${action.completed_steps ?? 0} steps completed · ${action.tool ?? handle?.tool ?? ""}`));
    if (!handle?.checkpoint_id) {
      card.append(h("p", {}, String(action.detail ?? "")));
      return card;
    }
    card.append(h("p", {}, "Check the destination before deciding. Sending the step again can repeat its effect."));
    const actions = h("div", {class:"row2"});
    const status = h("p", {role:"status"});
    const buttons = () => Array.from(actions.querySelectorAll("button")) as HTMLButtonElement[];
    const resolve = async (choice: string) => {
      buttons().forEach(button => { button.disabled = true; });
      try {
        const current = await this.api.tool("macro_status", {checkpoint_id: handle.checkpoint_id});
        if (current.status !== "outcome_unknown" || current.step !== handle.step ||
            !(current.options ?? []).includes(choice)) {
          status.textContent = current.status === "completed" ? "This macro run has already completed."
            : "The run has changed. Look at its current status before deciding.";
          return;
        }
        const out = await this.api.tool("macro_resolve",
          {checkpoint_id: handle.checkpoint_id, step: handle.step, choice});
        if (out.error) throw new Error(String(out.detail ?? out.error));
        status.textContent = out.status === "completed" ? "Recorded. The macro run completed."
          : out.status === "changed" ? "The run has changed. Look at its current status before deciding."
          : `The macro run is ${out.status}.${out.next_action?.detail ? ` ${out.next_action.detail}` : ""}`;
        if (out.status === "outcome_unknown" && out.recovery) card.append(this.uncertainMacro(out));
      } catch (e) {
        status.textContent = `Look at the run's status before trying again. ${(e as Error).message}`;
        buttons().forEach(button => { button.disabled = false; });
      }
    };
    for (const [value, label] of [["applied", "Record step as already applied"], ["retry", "Send this step again"]]) {
      if ((handle.options ?? []).includes(value)) actions.append(h("button", {class: "ghost", onclick: () => void resolve(value)}, label));
    }
    card.append(actions, status);
    return card;
  }

  handle(event: Event): void {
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
        // MF-027a: the final reply carries its id, so a review that arrives later is
        // placed beside this reply, not beside whichever came last.
        if (event.reply_id) bubble.dataset.replyId = String(event.reply_id);
        this.append(bubble);
        break;
      }
      case "tool_call": {
        const tool = String(event.tool);
        const write = this.hooks.effectOf(tool) !== "read";
        const args = (event.arguments ?? {}) as Record<string, any>;
        const target = toolTarget(args);
        const line = h("div", { class: `tool${write ? " write" : ""}` },
          h("code", {}, tool),
          target ? h("span", { class: "dim" }, ` (${target})`) : null,
          " · ", h("span", { class: "dim" }, "running"));
        if (target) line.dataset.target = target;
        this.rail.set(tool, [...(this.rail.get(tool) ?? []), line]);
        this.append(line);
        break;
      }
      case "tool_result": {
        const tool = String(event.tool);
        const effect = this.hooks.effectOf(tool);
        const waiting = this.rail.get(tool) ?? [];
        const line = waiting.shift() ?? h("div", { class: "tool" }, h("code", {}, tool));
        const result = (event.result ?? {}) as Record<string, any>;
        const summary = summarise(tool, result, this.hooks.openNote, effect);
        const target = line.dataset.target ?? "";
        if (target && summary.textContent === "done") {
          clear(line, h("code", {}, tool), h("span", { class: "dim" }, ` (${target})`), " · ", summary);
        } else {
          clear(line, h("code", {}, tool), " · ", summary);
        }
        if (["run_workflow","run_pipeline","run_sprint","run_resume","run_status"].includes(tool)) {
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
        // G3: a review's challenge that carries a failing input - only a person runs it.
        const runnable = (result.runnable ?? []) as { run_id: string; claim: string; input: string }[];
        if (runnable.length) this.append(h("div", { class: "note reviewed runnable" },
          "A review challenged these claims with a call that would show them wrong. Nothing has run.",
          h("ul", {}, runnable.map((r) => h("li", {}, `“${r.claim}” — `, h("code", {}, r.input), " ",
            this.runButton(r.run_id))))));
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
          if (row) clear(row as HTMLElement, h("em", {}, sentence(String(event.reason ?? event.outcome))));
        }
        this.syncWorkingIndicator();
        break;
      }
      case "reply_reviewed": {
        // The verdict on the last reply's note-backed claims, beside it, not in it.
        const challenged = (event.challenged ?? []) as { claim: string; note: string; counter_quote: string; reason: string }[];
        const held = Number(event.held ?? 0), unchecked = Number(event.unchecked ?? 0);
        const silent = (event.not_extracted ?? []) as string[];
        const over = Number(event.over_limit ?? 0);
        if (!held && !challenged.length && !unchecked && !event.status) break;
        const ambiguous = (event.ambiguous ?? []) as string[];
        const partly = (event.partly_checked ?? []) as { claim: string; note_path: string; reason: string }[];
        const target = event.reply_id ? Array.from(this.log.querySelectorAll<HTMLElement>("[data-reply-id]"))
          .find((el) => el.dataset.replyId === String(event.reply_id)) : undefined;
        const note = h("div", { class: "note reviewed", ...(event.reply_id ? { "data-review-of": String(event.reply_id) } : {}) },
          event.reply_id && !target ? h("div", { class: "dim small" }, "On an earlier reply:") : null,
          event.status ? `The review could not run (${event.status}).`
            : `Checked against the notes it cites: ${held} held${unchecked ? `, ${unchecked} unchecked` : ""}${challenged.length ? `, ${challenged.length} challenged` : ""}.`,
          challenged.length ? h("ul", {}, challenged.map((c: any) => h("li", {}, `⚑ “${c.claim}” — `,
            h("span", { class: "dim" }, c.counter_quote ? `${c.reason} [[${c.note}]] says: “${c.counter_quote}”`
              : `not found in [[${c.note}]]. ${c.reason}`),
            c.run_id ? h("div", {}, "Failing input: ", h("code", {}, String(c.input ?? "")), " ",
              this.runButton(String(c.run_id))) : null))) : null,
          silent.length ? h("div", { class: "dim small" }, `Nothing it says about ${silent.map((n) => `[[${n}]]`).join(", ")} was picked out to check.`) : null,
          over ? h("div", { class: "dim small" }, `${over} more claim${over === 1 ? " was" : "s were"} past the review limit (the effort setting) and not checked.`) : null,
          ambiguous.length ? h("div", { class: "dim small" }, `Not checked: ${ambiguous.map((n) => `[[${n}]]`).join(", ")} matches more than one note. Link it by its folder to have it checked.`) : null,
          partly.length ? h("ul", { class: "dim small" }, partly.map((p) => h("li", {}, `“${p.claim}” — ${p.note_path}: ${p.reason}.`))) : null,
          challenged.length ? h("div", { class: "dim small" }, event.late
            ? "This review finished after a newer turn began, so the librarian will not see these challenges. It is advice, not a verdict."
            : "The librarian sees these challenges in its next reply. It is advice, not a verdict.") : null);
        if (target) target.after(note); else this.append(note);
        break;
      }
      case "workflow_preflight": {
        const action = String(event.required_next_action ?? "the required task action");
        this.append(h("div", { class: "error" },
          "This thread was paused before another model call because the Core cannot currently offer ",
          h("code", {}, action), ". No model was blamed or switched. Repair the workflow surface, then retry. ",
          this.hooks.openModelPicker ? h("button", {
            class: "ghost", onclick: () => this.hooks.openModelPicker?.(),
          }, "Open model status") : null));
        break;
      }
      case "turn_done":
        this.pendingPermissions.clear();
        this.pendingQuestions.clear();
        this.setWorking(false);
        if (event.stopped === "cancelled") {
          this.append(h("div", { class: "tool" }, "Reply stopped."));
        } else if (event.stopped === "no_progress") {
          this.append(h("div", { class: "error" }, String(event.error ?? "The same step was refused again and again, so this turn stopped. "),
            " Look at the Plan pane for what the thread still needs."));
        } else if (event.stopped === "max_steps") {
          this.append(h("div", { class: "error" }, "Stopped after the step limit for one turn. ",
            "Say “continue” to carry on, or ask for a summary of where it got to."));
        } else if (event.stopped === "time_limit") {
          this.append(h("div", { class: "error" }, "Stopped at the time limit for one reply. ",
            "Say “continue” to carry on, or raise the effort setting for bigger questions."));
        } else if (event.stopped === "provider_error") {
          const copy = providerFailureCopy(event);
          this.append(h("div", { class: "error" }, `${copy.heading}: ${event.error}. `,
            copy.advice, " ",
            h("button", { class: "icon-btn", title: "Retry: send this again",
              "aria-label": "Retry", onclick: () => this.hooks.resend(this.lastUserText, true) },
              retryIcon()),
            this.hooks.openModelPicker ? h("button", { class: "ghost",
              onclick: () => this.hooks.openModelPicker?.(),
            }, "Choose another route") : null));
        }
        this.sessionOutcome((event.session as Session) ?? null);
        this.hooks.onSession((event.session as Session) ?? null);
        break;
      case "error":
        this.pendingPermissions.clear();
        this.pendingQuestions.clear();
        this.setWorking(false);
        if (event.failure_category === "local_environment") {
          this.append(h("div", { class: "error" }, "Local environment issue (not a model result): ",
            String(event.error)));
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
        const session = (event.session as any) ?? null;
        this.replay((session?.messages ?? []) as { role: string; text: string }[],
          Number(session?.min_rewind_index ?? 0));
        const label = String(session?.project || session?.question || "previous conversation");
        this.append(h("div", { class: "tool", title: String(session?.session ?? "") },
          `continuing the thread · ${label}`));
        // A question from before this thread was reopened has no live turn
        // still waiting on it (that call, if any, ended with the process
        // that was running it) - answering it now only records the answer;
        // it takes a fresh message to actually carry the thread on. Still
        // worth surfacing: an unanswered question is exactly what silently
        // stalled a resumed thread before.
        for (const q of (session?.questions ?? []) as any[]) {
          if (q.answer === null || q.answer === undefined) {
            this.questionCard({ type: "question_asked", question_id: q.id, question: q.question,
              kind: q.kind, options: q.options, session: session?.session } as unknown as Event);
          }
        }
        this.hooks.onSession(session as Session);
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
        // A question now really blocks the turn until answered (see
        // Waiters in tools/sessions.py), so the plan must show it - and
        // clear it once answered - without waiting for the (now-delayed)
        // tool result or the next turn_done. Answered from elsewhere (the
        // Plan panel, another tab): this card still needs marking done.
        const card = this.cards.get(this.questionKey(String(event.session ?? ""), String(event.question_id ?? "")));
        if (card && !card.classList.contains(cls("done"))) {
          card.classList.add(cls("done"));
          const row = card.querySelector(sel(".row"));
          if (row) clear(row as HTMLElement, h("em", {}, event.answered ? "Answered elsewhere." : "Timed out unanswered."));
        }
        const sessionId = String(event.session ?? "");
        if (sessionId) {
          this.api.tool("session_status", {}, sessionId)
            .then((out) => { if (!out.error) this.hooks.onSession(out as Session); })
            .catch(() => undefined);
        }
        break;
      }
    }
  }

  /** The coverage ledger (R13): each asked topic, its brief and verdict, and what was
   *  kept for it - context finds counted apart, since they do not answer it. */
  private coverage(session: Session): HTMLElement | null {
    const ledger = ((session?.completion?.ledger ?? session?.coverage) ?? []) as any[];
    if (!ledger.length) return null;
    const mark: Record<string, string> = { covered: "✓ covered", partial: "◐ partial", gap: "✗ gap",
      open: "○ open", "no brief": "○ no brief yet" };
    return h("div", { class: "coverage" }, h("h3", {}, "Coverage"),
      h("ul", {}, ledger.map((r) => h("li", {}, h("strong", {}, String(r.topic)),
        ` · ${r.brief || "no brief"} · ${mark[r.verdict] ?? r.verdict}`,
        (r.kept ?? []).length ? h("span", { class: "dim" }, ` · ${r.kept.length} kept`) : null,
        (r.context ?? []).length ? h("span", { class: "dim" }, ` · ${r.context.length} context only`) : null))));
  }

  /** R7 (2026-12-09): this thread's and the library's model spend, read only from
   *  /api/budget (the usage rows tagged with this session), never from call counts. */
  private spendBadge(session: Session): HTMLElement | null {
    const id = String(session?.session ?? "");
    if (!id) return null;
    const badge = h("p", { class: "dim spend-badge", "data-session": id }, "Spend: checking…");
    const money = (n: unknown) => (typeof n === "number" ? `$${n.toFixed(4)}` : "?");
    this.api.get(`/api/budget?session=${encodeURIComponent(id)}`).then((out: any) => {
      const mine = out?.session ?? {};
      const unpriced = Number(mine.unpriced_calls ?? 0);
      const ceiling = typeof out?.ceiling_usd === "number" ? ` of ${money(out.ceiling_usd)}` : "";
      badge.textContent = `This thread: ${money(mine.spent_usd)} over ${Number(mine.calls ?? 0)} model calls`
        + (unpriced ? ` (${unpriced} unpriced)` : "")
        + ` · Library: ${money(out?.committed_usd)}${ceiling}`;
      badge.title = "Model spend recorded for this thread's session, and the library's committed "
        + "spend (spent, reserved and unknown-outcome liability) against its ceiling.";
    }).catch(() => { badge.textContent = "Spend: unavailable"; });
    return badge;
  }

  /** R11: a spent budget with the phase unfinished is the person's to extend. */
  private extendBudget(session: Session): HTMLElement | null {
    if (!session?.budget_spent || session.status !== "open") return null;
    return h("button", { class: "ghost", title: "Give this phase ten more calls",
      onclick: async (e: globalThis.Event) => {
        (e.currentTarget as HTMLButtonElement).disabled = true;
        try {
          const out = await this.api.tool("extend_budget", { add: 10 }, String(session.session ?? ""));
          if (out.error) throw new Error(String(out.detail ?? out.error));
          if (out.session) this.hooks.onSession(out.session as Session);
        } catch (err) {
          this.append(h("div", { class: "error" }, `Could not extend the budget: ${(err as Error).message}`));
        }
      } }, "Extend budget (+10 calls)");
  }

  private sessionOutcome(session: Session): void {
    if (!session) return;
    this.outcomeCard?.remove();
    if (session.status === "closed") {
      this.outcomeCard = h("div", { class: "session-outcome closed", role: "status" },
        h("strong", {}, "Thread closed"),
        session.summary ? h("div", {}, String(session.summary)) : null,
        session.gaps ? h("div", { class: "dim" }, `Gaps: ${session.gaps}`) : null,
        this.coverage(session));
      this.append(this.outcomeCard);
      return;
    }
    const openItems = (session.open_items ?? []) as string[];
    const parked = session.status === "parked";
    this.outcomeCard = h("div", { class: "session-outcome open", role: "status" },
      h("strong", {}, `${parked ? "Thread parked" : "Thread still open"} · ${String(session.phase ?? "work in progress")}`),
      openItems.length ? h("ul", {}, openItems.slice(0, 5).map((item) => h("li", {}, item))) : null,
      session.next ? h("p", {}, String(session.next)) : null,
      this.coverage(session),
      this.extendBudget(session),
      parked ? h("p", { class: "dim" }, "Reopen this thread from Sessions to continue.")
        : h("button", { class: "ghost", onclick: () => this.hooks.continueSession() }, "Continue from next step"));
    this.append(this.outcomeCard);
  }

  /** UX-01: the Core projects this from the audited Session ledger. The UI
   * explains and acts on that projection; it never derives closure state. */
  private predicateInspector(session: Session): HTMLElement | null {
    if (!session) return null;
    const view = session?.predicate_inspector as Record<string, any> | undefined;
    if (!view) return null;
    const requirements = inspectorRequirements(view);
    // MF-009: the Core always sends `invalid`, as "" when the history is sound,
    // so read whichever is non-empty. A halted history says so even when it
    // records no requirements.
    const invalid = String(view.invalid || "");
    const halted = invalid || String(view.legacy || "");
    if (!requirements.length && !halted) return null;
    const actionable = view.actionable !== false && session.status !== "closed" && !halted;
    const edits = (Array.isArray(session.audit?.external_edits) ? session.audit.external_edits : []) as any[];

    return h("section", { class: "predicate-inspector", "aria-label": "Requirement predicates" },
      h("h3", {}, "Requirements"),
      h("p", { class: "dim inspector-scope" },
        "Checks support only the exact predicate shown. Person acceptance is a separate judgment; it is not verification."),
      halted ? h("div", { class: "inspector-halted", role: "status" },
        h("p", { class: "warn-text" },
          `This audit history is ${invalid ? "invalid" : "legacy"} and is read-only: ${halted}`),
        h("p", { class: "dim" }, "It stays as it is. New audited work starts in a separate thread."),
        this.hooks.newThread
          ? h("button", { class: "ghost", onclick: () => this.hooks.newThread?.() }, "Start a new thread")
          : null) : null,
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
        return h("div", { class: `requirement-card status-${safeClass(status)}` },
          h("div", { class: "requirement-heading" }, h("strong", {}, rid),
            h("span", { class: `inspector-state state-${safeClass(status)}` }, statusLabel(status))),
          requirement.text ? h("p", {}, String(requirement.text)) : null,
          h("p", { class: "dim inspector-meta" },
            closure ? `${closureLabel(closure)} · ` : "", `revision ${String(requirement.revision ?? 1)}`),
          requirement.stop ? stopReasonView(requirement.stop) : null,
          predicates.map((predicate) => this.predicateRow(predicate, rid)),
          actionable && (status === "blocked" || status === "failed")
            ? this.reviseForm(session, requirement, actionStatus) : null,
          !actionable ? null
            : this.inspectorActions(session, rid, closure, artifacts, actionStatus, statusKey),
          actionStatus);
      }),
      actionable && session.purpose === "audited" ? this.skeletonView(session) : null);
  }

  // MF-010: the inspector is rebuilt on every state update, so its local state
  // is kept by session and requirement across rebuilds.
  private disclosures = new Set<string>();
  private drafts = new Map<string, string>();
  private actionStatuses = new Map<string, { kind: "updating" | "refused" | "error"; value?: any }>();
  private skeletonCache = new Map<string, Promise<any>>();

  private inspectorKey(session: Session, kind: string, requirement: string, artifact = ""): string {
    return [String(session?.session ?? ""), kind, requirement, artifact].join(":");
  }

  private renderActionStatus(key: string, status: HTMLElement): void {
    const saved = this.actionStatuses.get(key);
    if (!saved) return;
    if (saved.kind === "updating") clear(status, h("span", { class: "dim" }, "Updating…"));
    else if (saved.kind === "refused") clear(status, refusalView(saved.value));
    else clear(status, h("span", { class: "error" }, String(saved.value ?? "The action failed.")));
  }

  private disclosure(key: string, summary: string, ...body: (Node | null)[]): HTMLElement {
    return h("details", { class: "inspector-disclosure", open: this.disclosures.has(key),
      ontoggle: (e: globalThis.Event) => {
        if ((e.currentTarget as HTMLDetailsElement).open) this.disclosures.add(key);
        else this.disclosures.delete(key);
      } }, h("summary", {}, summary), ...body);
  }

  /** MF-010: a blocked or failed requirement reopens by revision. Only its
   *  wording changes here: the predicates, the closure and every verifier the
   *  person named, with its parameters, are sent back exactly as projected. */
  private reviseForm(session: Session, requirement: Record<string, any>, status: HTMLElement): HTMLElement {
    const rid = String(requirement.id ?? "");
    const draftKey = this.inspectorKey(session, "revise", rid);
    const statusKey = this.inspectorKey(session, "status", rid);
    const original = String(requirement.text ?? "");
    const predicates = (Array.isArray(requirement.predicates) ? requirement.predicates : []) as any[];
    const verifiers: Record<string, unknown> = {};
    for (const p of predicates) {
      if (p?.verifier?.id) verifiers[String(p.text)] = { verifier: String(p.verifier.id), params: { ...(p.subject ?? {}) } };
    }
    const text = h("textarea", { class: "f short", "aria-label": `Revised wording for ${rid}` }) as HTMLTextAreaElement;
    text.value = this.drafts.get(draftKey) ?? original;
    const save = h("button", { class: "ghost" }, "Revise and reopen") as HTMLButtonElement;
    const sync = () => { save.disabled = !text.value.trim() || text.value.trim() === original.trim(); };
    text.oninput = () => { this.drafts.set(draftKey, text.value); sync(); };
    sync();
    save.onclick = () => {
      void this.inspectorAction(session, "set_requirement", {
        requirement_id: rid, text: text.value.trim(), closure: String(requirement.closure ?? "authoritative"),
        predicates: predicates.map((p) => String(p.text)), verifiers }, save, status, statusKey, [draftKey]);
    };
    return this.disclosure(this.inspectorKey(session, "disclosure", `revise:${rid}`), "Revise the wording and reopen",
      h("p", { class: "dim" }, "Only the wording changes. The predicates and the verifiers you named, with their "
        + "parameters, are kept exactly. A revision reopens the requirement and makes earlier results stale."),
      text, h("div", { class: "inspector-action-row" }, save));
  }

  /** MF-010: the contract skeleton, read only when the person opens it. */
  private skeletonView(session: Session): HTMLElement {
    const sessionId = String(session?.session ?? "");
    const body = h("div", { class: "inspector-skeleton" }, h("p", { class: "dim" }, "Loading…"));
    const load = async () => {
      let pending: Promise<any> | undefined;
      try {
        pending = this.skeletonCache.get(sessionId);
        if (!pending) {
          pending = this.api.get("/api/session/skeleton");
          this.skeletonCache.set(sessionId, pending);
        }
        const out = await pending;
        clear(body, out.skeleton
          ? h("pre", { class: "checkpoint-evidence" }, JSON.stringify(out.skeleton, null, 2))
          : h("p", { class: "dim" }, `No skeleton: ${String(out.reason ?? "none is being prepared")}.`));
      } catch (e) {
        if (pending && this.skeletonCache.get(sessionId) === pending) this.skeletonCache.delete(sessionId);
        clear(body, h("p", { class: "error" }, (e as Error).message));
      }
    };
    const view = this.disclosure(this.inspectorKey(session, "disclosure", "skeleton"), "Contract skeleton", h("p", { class: "dim" },
      "admit_contract's arguments built from your bindings alone. A predicate with no verifier you named is "
        + "listed under needs, never guessed."), body);
    view.addEventListener("toggle", () => { if ((view as HTMLDetailsElement).open) void load(); });
    if ((view as HTMLDetailsElement).open) void load();
    return view;
  }

  private predicateRow(predicate: Record<string, any>, requirementId: string): HTMLElement {
    const result = (predicate.latest_result ?? predicate.result ?? {}) as Record<string, any>;
    const id = String(predicate.id ?? predicate.predicate_id ?? `${requirementId}.?`);
    const text = String(predicate.text ?? predicate.predicate ?? predicate.statement ?? "Unnamed predicate");
    const outcome = String(predicate.outcome ?? predicate.status ?? result.outcome ?? "not_checked");
    const stale = Boolean(predicate.stale ?? result.stale);
    const verifier = (predicate.verifier ?? predicate.authority ?? {}) as string | Record<string, any>;
    const verifierId = typeof verifier === "string" ? verifier
      : String(verifier.id ?? verifier.verifier ?? predicate.verifier_id ?? "");
    const verifierKind = typeof verifier === "string" ? String(predicate.verifier_kind ?? "")
      : String(verifier.kind ?? predicate.verifier_kind ?? "");
    const strength = String(result.strength ?? predicate.strength
      ?? (typeof verifier === "string" ? "" : verifier.max_strength ?? ""));
    const rawDecision = predicate.decision_path ?? predicate.decision?.path ?? predicate.decision ?? "";
    const decision = typeof rawDecision === "string" ? rawDecision : "";
    const subject = (predicate.bound_subject ?? predicate.subject ?? predicate.binding
      ?? (typeof verifier === "string" ? {} : verifier.params ?? {})) as Record<string, any>;
    const missing = (predicate.missing_subject_keys ?? predicate.missing_bindings ?? subject.missing ?? []) as unknown;
    const mismatches = predicate.subject_mismatches as unknown;
    const subjectValues = Object.entries(subject).filter(([key, value]) =>
      key !== "missing" && key !== "bound" && value !== undefined && value !== null && value !== "");
    const exactStatement = String(result.statement ?? predicate.result_statement
      ?? predicate.established_statement ?? "");
    const artifacts = namedRows(result.artifacts, "id");
    const open = stale || !["pass", "verified", "human_accepted"].includes(outcome);

    return h("details", { class: `predicate-row outcome-${safeClass(stale ? "stale" : outcome)}`, open },
      h("summary", {}, h("code", {}, id), h("span", {}, text),
        h("span", { class: `inspector-state state-${safeClass(stale ? "stale" : outcome)}` },
          stale ? "stale" : statusLabel(outcome))),
      h("div", { class: "predicate-detail" },
        h("p", {}, h("strong", {}, "Decision path: "), decisionLabel(decision)),
        verifierId ? h("p", {}, h("strong", {}, "Check: "), verifierId,
          verifierKind ? ` · ${verifierKind}` : "", strength ? ` · ${strength}` : "")
          : h("p", { class: "dim" }, "No check has been named for this predicate."),
        subjectValues.length ? h("p", {}, h("strong", {}, "Bound subject: "),
          subjectValues.map(([key, value]) => `${key} = ${displayValue(value)}`).join(" · "))
          : h("p", { class: "dim" }, "No subject is bound."),
        Array.isArray(missing) && missing.length ? h("p", { class: "warn-text" },
          `Missing subject binding: ${missing.map(String).join(", ")}. A pass can be partial, but cannot verify this predicate.`) : null,
        Array.isArray(mismatches) && mismatches.length ? h("p", { class: "warn-text" },
          `The latest check does not match the bound subject: ${mismatches.map(String).join(", ")}. It cannot verify this predicate.`) : null,
        exactStatement ? h("p", {}, h("strong", {}, "Established statement: "), exactStatement)
          : h("p", { class: "dim" }, "No current check statement."),
        result.id ? h("p", { class: "dim" }, `Result ${String(result.id)}${result.epoch !== undefined
          ? ` · epoch ${String(result.epoch)}` : ""}${artifacts.length
            ? ` · artifacts ${artifacts.map((artifact) => String(artifact.id ?? artifact.artifact ?? "?")).join(", ")}` : ""}`) : null,
        stale ? h("p", { class: "warn-text" }, String(predicate.stale_reason ?? result.stale_reason
          ?? "This result belongs to an earlier session state and is not current evidence.")) : null));
  }

  private inspectorActions(session: Session, requirement: string, closure: string,
                           artifacts: Record<string, any>[], status: HTMLElement, statusKey: string): HTMLElement {
    const evidenceKey = this.inspectorKey(session, "evidence", requirement);
    const evidence = h("input", { type: "text", "aria-label": `Evidence needed for ${requirement}`,
      placeholder: "Evidence or check needed" }) as HTMLInputElement;
    evidence.value = this.drafts.get(evidenceKey) ?? "";
    const updating = this.actionStatuses.get(statusKey)?.kind === "updating";
    const request = h("button", { class: "ghost", disabled: updating || !evidence.value.trim() }, "Request evidence") as HTMLButtonElement;
    evidence.oninput = () => { this.drafts.set(evidenceKey, evidence.value); request.disabled = !evidence.value.trim(); };
    request.onclick = () => {
      const what = evidence.value.trim();
      if (what) void this.inspectorAction(session, "request_evidence", { requirement, what }, request, status,
        statusKey, [evidenceKey]);
    };
    const rows: HTMLElement[] = [h("div", { class: "inspector-action-row" }, evidence, request)];

    // Accept/reject is offered only for artifacts explicitly projected on this requirement.
    for (const artifact of artifacts) {
      const id = String(artifact.id ?? artifact.artifact ?? "");
      if (!id) continue;
      const reasonKey = this.inspectorKey(session, "reject", requirement, id);
      const reason = h("input", { type: "text", "aria-label": `Reason for rejecting ${id}`,
        placeholder: "Reason if rejecting" }) as HTMLInputElement;
      reason.value = this.drafts.get(reasonKey) ?? "";
      const accept = h("button", { class: "ghost", disabled: updating }, "Accept") as HTMLButtonElement;
      const reject = h("button", { class: "ghost", disabled: updating || !reason.value.trim() }, "Reject") as HTMLButtonElement;
      reason.oninput = () => { this.drafts.set(reasonKey, reason.value); reject.disabled = !reason.value.trim(); };
      accept.onclick = () => void this.inspectorAction(session, "accept_artifact",
        { requirement, artifact: id }, accept, status, statusKey);
      reject.onclick = () => {
        const why = reason.value.trim();
        if (why) void this.inspectorAction(session, "reject_artifact",
          { requirement, artifact: id, reason: why }, reject, status, statusKey, [reasonKey]);
      };
      rows.push(h("div", { class: "inspector-artifact" },
        h("div", {}, h("strong", {}, id), artifact.path ? " · " : "",
          artifact.path ? link(String(artifact.path), pathName(String(artifact.path)), this.hooks.openNote) : null),
        h("p", { class: "dim" }, closure === "human_judgment"
          ? "Accept records your judgment about this exact artifact; it does not turn it into verified evidence."
          : "Accept records your judgment separately from Core verification."),
        h("div", { class: "inspector-action-row" }, accept, reason, reject)));
    }
    return h("div", { class: "inspector-actions" }, rows);
  }

  private async inspectorAction(session: Session, tool: string, args: Record<string, unknown>,
                                button: HTMLButtonElement, status: HTMLElement, statusKey: string,
                                clearDraftKeys: string[] = []): Promise<void> {
    button.disabled = true;
    this.actionStatuses.set(statusKey, { kind: "updating" });
    clear(status, h("span", { class: "dim" }, "Updating…"));
    try {
      const sessionId = String(session?.session ?? "");
      const out = await this.api.tool(tool, args, sessionId);
      if (out.error || out.refused) {
        // MF-010: a refusal keeps its code and structured details, on demand.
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
      this.hooks.onSession(fresh as Session);
    } catch (error) {
      button.disabled = false;
      this.actionStatuses.set(statusKey, { kind: "error", value: (error as Error).message });
      clear(status, h("span", { class: "error" }, (error as Error).message));
    }
  }

  /** G3: a person's "Run it" - one function call in a Docker sandbox with no network.
   *  MF-027c: Docker is checked first, and while it is unavailable the button says why and
   *  sends nothing. A verdict replaces the button only when the run left execution evidence. */
  private runButton(runId: string): HTMLElement {
    const out = h("span", { class: "run-claim" });
    const why = h("span", { class: "dim small" });
    const button = h("button", { class: "ghost", title: "Runs this one call in a Docker container with no network and the repository read-only. Needs Docker Desktop running.",
      onclick: async () => {
        (button as HTMLButtonElement).disabled = true;
        if (!(await ready(true))) return;
        clear(out, h("span", { class: "dim" }, "running in the sandbox…"));
        try {
          const r = await this.api.post("/api/claims/run", { id: runId });
          if (r.error) clear(out, h("span", { class: "error" }, String(r.detail ?? r.error)));
          else if (!r.evidence) clear(out, h("span", { class: "error" }, "The run left no evidence, so there is no verdict to show."));
          else clear(out, h("strong", {}, String(r.verdict).replace(/_/g, " ")), ` — ${r.detail} (${r.version})`);
        } catch (e) {
          clear(out, h("span", { class: "error" }, (e as Error).message));
        }
      } }, "Run it") as HTMLButtonElement;
    const again = h("button", { class: "ghost", hidden: true, onclick: () => void ready(true) }, "Check again") as HTMLButtonElement;
    const ready = async (fresh: boolean): Promise<boolean> => {
      let check: { available?: boolean; detail?: string };
      try {
        check = await this.api.get(`/api/claims/preflight${fresh ? "?fresh=1" : ""}`);
      } catch (e) {
        check = { available: false, detail: (e as Error).message };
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

  private permission(event: Event): void {
    // A reload replays pending requests from state while the stream may deliver the same one:
    // one card per request (2026-11-19 workflow review: two cards, and Deny on one 404ed).
    const existing = this.cards.get(String(event.id));
    if (existing && existing.isConnected) return;
    const args = (event.arguments ?? {}) as Record<string, string>;
    const preview = (event.preview ?? null) as Record<string, string> | null;
    // A previewed change (project_edit) shows its diff, not its raw arguments. Only a preview
    // with a path or a diff replaces them: a publication-review preview carries neither, and
    // a write after reading graph content showed an empty card (F-B4-12).
    const changed = preview && (preview.path || preview.diff) ? preview : null;
    const detail = changed ? `${changed.path ?? ""}` : null;
    const review = preview?.publication_review
      ? h("div", { class: "dim" }, String(preview.publication_review)) : null;
    // Every argument, one per line, in a box that scrolls: the first three joined on one line hid a
    // `rows` list from the person approving the write (2026-12-03). Long values arrive clipped by the
    // Core with their full length; a list or object arrives as JSON text.
    const argLines = !changed && event.tool !== "sandbox_output" && Object.keys(args).length
      ? h("pre", { class: "args", style: "max-height:14em;overflow:auto;white-space:pre-wrap;margin:.3em 0" },
          Object.entries(args).map(([k, v]) => `${k}: ${v}`).join("\n"))
      : null;
    const diff = preview?.diff ? h("pre", { class: "diff" }, String(preview.diff).split("\n").map((line) =>
      h("span", { class: line.startsWith("+") && !line.startsWith("+++") ? "add"
        : line.startsWith("-") && !line.startsWith("---") ? "del" : "" }, line + "\n"))) : null;
    const answer = (value: string) => async () => {
      try {
        await this.api.post("/api/permission", { id: event.id, answer: value });
      } catch (e) {
        this.append(h("div", { class: "error" }, `Could not answer: ${(e as Error).message}`));
      }
    };
    const actionLabel = String(event.action_label || (event.effect === "read" ? "run" : "write"));
    const card = h("div", { class: "perm", role: "group", "aria-label": "Permission needed" },
      h("strong", {}, "Permission needed"), " · ", h("code", {}, String(event.tool)),
      ` wants to ${actionLabel}`,
      event.tool === "sandbox_output" ? h("div",{},h("strong",{},"Keep the files this run writes?"),
        h("p",{},"Destination: ",String(args.writes_to ?? "unreported")),h("p",{},"During execution: ",String(args.while_running ?? "unreported")),
        h("p",{},"After execution: ",String(args.after_the_run ?? "unreported"))) : detail ? h("div", { class: "dim" }, detail) : argLines,
      diff, review,
      event.always_ask ? h("div", { class: "dim" }, "Asked before every change: allowing it applies this one only.") : null,
      h("div", { class: "row" },
        h("button", { onclick: answer("allow_once") }, event.always_ask ? "Apply this change" : "Allow once"),
        // With no session open there is no session to allow it for: the grant lasts until Librarian stops.
        event.always_ask ? null : h("button", { onclick: answer("allow_session") },
          event.session ? "Allow for this session" : "Allow until Librarian stops"),
        h("button", { onclick: answer("deny") }, "Deny")));
    this.cards.set(String(event.id), card);
    this.append(card);
    (card.querySelector("button") as HTMLButtonElement | null)?.focus();
  }

  /** A question the session asked (`ask_user` / a phase's own required field,
   *  e.g. BRIEF_REQUIRED) - the same blocking handshake as a permission
   *  request (`Waiters` in tools/sessions.py mirrors `Broker.check()`), so it
   *  gets the same treatment: a card right here, impossible to miss, instead
   *  of a silent wait only the Plan panel showed. Answering it wakes the
   *  turn's own blocked call directly. */
  private questionCard(event: Event): void {
    const id = String(event.question_id ?? "");
    const sessionId = String(event.session ?? "");
    if (!id || this.cards.has(this.questionKey(sessionId, id))) return;   // already shown (a reconnect, say)
    const options = (event.options ?? null) as string[] | null;
    const row = h("div", { class: "row" });
    const send = async (value: string) => {
      if (!value.trim()) return;
      clear(row, h("em", {}, "Answering…"));
      try {
        const out = await this.api.tool("answer", { question_id: id, answer: value }, sessionId);
        if (out.error) throw new Error(String(out.detail ?? out.error));
        clear(row, h("em", {}, out.resumed
          ? `Answered: “${value}”` : `Answered: “${value}” - carrying the thread on.`));
        card.classList.add(cls("done"));
        if (out.session) this.hooks.onSession(out.session);
        // A thread reopened after a restart has no live turn waiting on this answer, so it was
        // only recorded. The answer is the person's go-ahead: carry on without asking them to type.
        if (!out.resumed) this.hooks.resend("Carry on from my answer.");
      } catch (e) {
        clear(row, h("div", { class: "error" }, (e as Error).message),
          h("button", { onclick: () => void send(value) }, "Retry"));
      }
    };
    if (options && options.length) {
      row.append(...options.map((o) => h("button", { onclick: () => void send(o) }, o)));
    } else {
      const input = h("input", { type: "text", "aria-label": String(event.question ?? ""),
        placeholder: "Your answer" }) as HTMLInputElement;
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); void send(input.value); }
      });
      row.append(input, h("button", { onclick: () => void send(input.value) }, "Answer"));
    }
    const offering = offeringAsked(event);
    if (offering && this.hooks.openOffering) {
      row.append(h("button", { class: "ghost", onclick: () => this.hooks.openOffering!(offering) }, "Read the draft"));
    }
    const card = h("div", { class: "perm", role: "group", "aria-label": "Question" },
      h("strong", {}, "The librarian is asking"), " · ",
      h("span", { class: "dim" }, String(event.kind ?? "clarify")),
      h("div", {}, String(event.question ?? "")), row);
    this.cards.set(this.questionKey(sessionId, id), card);
    this.append(card);
    (card.querySelector("input, button") as HTMLElement | null)?.focus();
  }

  // -- the plan -----------------------------------------------------------
  renderPlan(session: Session): void {
    if (!session) {
      clear(this.plan,
        h("p", { class: "dim" }, "No thread yet. Sessions ▾ picks one up; the librarian opens one when it needs to."));
      return;
    }
    const phases: string[] = session.phases ?? [];
    const current = phases.indexOf(session.phase);
    const questions = (session.questions ?? []).filter((q: any) => q.answer === null || q.answer === undefined);
    const libraryItems = (session.library_items ?? []) as any[];
    const libraryCounts = session.library_item_counts ?? libraryItems.reduce((counts: Record<string, number>, item) => {
      counts[item.status] = (counts[item.status] ?? 0) + 1;
      return counts;
    }, {});
    const libraryItemCount = Number(session.library_item_count ?? libraryItems.length);
    clear(this.plan,
      h("h3", {}, "Phases"),
      h("ul", {}, phases.map((p, i) => h("li", { class: i > current ? "dim" : "" },
        `${i < current ? "☑" : i === current ? "◐" : "○"} ${PHASE_LABEL[p] ?? p}`,
        i === current && session.budget_left !== undefined
          ? h("span", { class: "dim" }, ` · ${session.budget_left} calls left`) : null))),
      this.extendBudget(session),
      this.spendBadge(session),
      questions.length ? h("h3", {}, "Waiting for you") : null,
      questions.map((q: any) => this.question(session, q)),
      (() => {
        const nextRaw = String(session.next ?? "");
        const nextText = humanizePlanText(nextRaw);
        const openItems = ((session.open_items ?? []) as string[]).filter((t) => {
          const norm = humanizePlanText(t).trim().toLowerCase();
          return norm && norm !== nextText.trim().toLowerCase() && t.trim().toLowerCase() !== nextRaw.trim().toLowerCase();
        });
        return [
          nextText ? h("h3", {}, "Next") : null,
          nextText ? h("p", { title: nextRaw !== nextText ? nextRaw : undefined }, nextText) : null,
          openItems.length ? h("h3", {}, "Open") : null,
          openItems.length ? h("ul", {}, openItems.map((t) => {
            const ht = humanizePlanText(t);
            return h("li", { title: ht !== t ? t : undefined }, ht);
          })) : null,
        ];
      })(),
      this.predicateInspector(session),
      this.coverage(session),
      Object.keys(session.briefs ?? {}).length ? h("h3", {}, "Briefs") : null,
      Object.entries(session.briefs ?? {}).map(([id, b]: [string, any]) =>
        h("p", {}, h("strong", {}, id), ` ${b.need ?? ""}`, b.status === "closed" ? h("span", { class: "dim" }, " · closed") : null)),
      libraryItemCount ? h("h3", {}, `Library sources · ${libraryItemCount}`) : null,
      libraryItemCount ? h("p", { class: "dim" }, Object.entries(libraryCounts)
        .map(([status, count]) => `${count} ${status}`).join(" · ")) : null,
      libraryItems.length ? h("ul", {}, libraryItems.slice(-12).map((item) => h("li", {},
        item.path ? link(item.path, String(item.source ?? item.path), this.hooks.openNote)
          : String(item.source ?? item.id), ` · ${item.status}`))) : null,
      (session.checkpoints ?? []).length ? h("h3", {}, `Checkpoint, round ${(session.checkpoints ?? []).length}`) : null,
      (session.checkpoints ?? []).slice(-1).map((c: any) => h("ul", {},
        h("li", {}, `Learned: ${c.learned ?? ""}`),
        (c.subthreads ?? []).length ? h("li", {}, `Open: ${(c.subthreads ?? []).length} sub-threads`) : null,
        (c.next_targets ?? []).length ? h("li", {}, `Next: ${(c.next_targets ?? []).join(", ")}`) : null)),
      (session.writes ?? []).length ? h("h3", {}, "Written") : null,
      // One line per note: a note written twice in a thread is listed once.
      (session.writes ?? []).length ? h("ul", {}, (session.writes as any[])
        .filter((w, i, all) => !w.path || all.findIndex((x) => x.path === w.path) === i)
        .map((w) => h("li", {}, w.path && !String(w.tool ?? "").startsWith("project_")
          ? link(w.path, pathName(w.path), this.hooks.openNote)
          : w.path ? h("span", {}, h("code", {}, String(w.path)), " ", h("span", { class: "dim" }, "(project file)")) : w.tool))) : null);
  }

  private question(session: Session, q: any): HTMLElement {
    const box = h("div", { class: "question" }, h("p", {}, q.question));
    const send = async (answer: string) => {
      try {
        const out = await this.api.tool("answer", { question_id: q.id, answer }, session?.session ?? "");
        if (out.error) throw new Error(String(out.detail ?? out.error));
        this.hooks.onSession(out.session ?? session);
        // As in the chat card: a reopened thread has no live turn waiting, so the answer
        // is the go-ahead to carry on.
        if (!out.resumed) this.hooks.resend("Carry on from my answer.");
      } catch (e) {
        box.append(h("div", { class: "error" }, (e as Error).message));
      }
    };
    const offering = offeringAsked(q);
    if ((q.options ?? []).length) {
      box.append(h("div", { class: "row" }, (q.options as string[]).map((o) =>
        h("button", { onclick: () => send(o) }, o)),
        offering && this.hooks.openOffering
          ? h("button", { class: "ghost", onclick: () => this.hooks.openOffering!(offering) }, "Read the draft") : null));
    } else {
      const input = h("input", { type: "text", "aria-label": q.question, placeholder: "Your answer" }) as HTMLInputElement;
      box.append(h("div", { class: "row" }, input,
        h("button", { onclick: () => input.value.trim() && send(input.value.trim()) }, "Answer")));
    }
    return box;
  }
}

/** Accept either the keyed projection used by the Core or an array from an
 * older/custom host. Keys are copied only as fallback ids. */
function inspectorRequirements(view: Record<string, any>): Record<string, any>[] {
  const direct = namedRows(view.requirements, "id");
  if (direct.length) return direct;
  const grouped = new Map<string, Record<string, any>>();
  for (const row of namedRows(view.predicates, "id")) {
    const requirement = String(row.requirement ?? "Requirement");
    let parent = grouped.get(requirement);
    if (!parent) {
      parent = { id: requirement, text: row.requirement_text, closure: row.closure,
        status: row.status, revision: row.revision, predicates: [] };
      grouped.set(requirement, parent);
    }
    parent.predicates.push({ ...row, text: row.predicate ?? row.text,
      outcome: row.outcome ?? row.result?.outcome ?? (row.result?.stale ? "stale" : "not_checked"),
      verifier: row.verifier ?? row.authority, decision_path: row.decision_path ?? row.decision?.path,
      missing_subject_keys: row.missing_subject_keys ?? row.missing_bindings });
  }
  return [...grouped.values()];
}

function namedRows(value: unknown, idKey: string): Record<string, any>[] {
  if (Array.isArray(value)) return value.flatMap((row) => {
    if (row && typeof row === "object") return [row as Record<string, any>];
    return row === undefined || row === null || row === "" ? [] : [{ [idKey]: String(row) }];
  });
  if (!value || typeof value !== "object") return [];
  return Object.entries(value as Record<string, unknown>).map(([id, raw]) => {
    if (raw && typeof raw === "object" && !Array.isArray(raw))
      return { [idKey]: id, ...(raw as Record<string, any>) };
    return { [idKey]: id, value: raw };
  });
}

function predicateRows(value: unknown, requirementId: string): Record<string, any>[] {
  if (Array.isArray(value)) return value.filter((row) => row && typeof row === "object");
  if (!value || typeof value !== "object") return [];
  return Object.entries(value as Record<string, unknown>).map(([text, raw], index) => {
    if (raw && typeof raw === "object" && !Array.isArray(raw))
      return { text, id: `${requirementId}.p${index + 1}`, ...(raw as Record<string, any>) };
    return { text, id: `${requirementId}.p${index + 1}`, outcome: raw };
  });
}

function safeClass(value: string): string {
  return value.toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-|-$/g, "") || "unknown";
}

/** MF-009: the file edits the Core recorded (`audit.external_edits`). Every
 *  edit advances the audit epoch, which stales every earlier check, so the
 *  list names what changed without claiming which requirement it affected. */
function changedFiles(edits: any[]): HTMLElement {
  return h("div", { class: "inspector-edits" },
    h("h4", {}, "Files changed after earlier checks"),
    h("p", { class: "dim" }, "Each change advanced the audit epoch, so every requirement checked before it is"
      + " stale, not only those that read the changed file."),
    h("ul", {}, edits.map((edit) => h("li", {},
      h("code", {}, String(edit.path ?? "")),
      ` · ${String(edit.source ?? "edited")}${edit.fingerprint === "" ? " · deleted" : ""}`
        + `${edit.epoch !== undefined ? ` · epoch ${String(edit.epoch)}` : ""}`))));
}

function statusLabel(value: string): string {
  const labels: Record<string, string> = {
    not_checked: "not checked", no_suitable_tool: "no suitable tool",
    human_accepted: "person accepted", inconclusive: "inconclusive",
  };
  return labels[value] ?? value.replace(/_/g, " ");
}

function closureLabel(value: string): string {
  const labels: Record<string, string> = {
    authoritative: "Core-verifiable requirement",
    partial: "Partial evidence requirement",
    human_judgment: "Person-acceptance requirement",
  };
  return labels[value] ?? value.replace(/_/g, " ");
}

function decisionLabel(value: string): string {
  const labels: Record<string, string> = {
    core_verification: "Core verification from exact or bounded checks",
    person_acceptance: "Person acceptance of an exact artifact — not verification",
    partial_only: "Advisory or partial support only",
    partial: "Advisory or partial support only",
    acceptance: "Person acceptance — not verification",
  };
  return labels[value] ?? (value ? value.replace(/_/g, " ") : "Not established yet");
}

function displayValue(value: unknown): string {
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try { return JSON.stringify(value); } catch { return String(value); }
}

function pathName(path: string): string {
  return path.split("/").pop()!.replace(/\.md$/, "");
}

function sentence(text: string): string {
  const t = text.trim();
  return t ? t[0].toUpperCase() + t.slice(1) + (/[.!?]$/.test(t) ? "" : ".") : "";
}

/** One past-tense line for a tool result. */
/** MF-010: why something was refused - its code and detail in line, and any
 *  structured fields (`details`, contract ids, paths) behind a disclosure. */
function refusalView(r: Record<string, any>): HTMLElement {
  const known = new Set(["error", "refused", "rule", "detail", "tool"]);
  const extra = Object.fromEntries(Object.entries(r).filter(([k]) => !known.has(k)));
  return h("div", { class: "refusal" }, `refused (${String(r.refused ?? r.error)}): ${String(r.detail ?? "")}`,
    Object.keys(extra).length ? h("details", { class: "refusal-details" }, h("summary", {}, "Details"),
      h("pre", {}, JSON.stringify(extra, null, 2))) : null);
}

function stopReasonView(stop: Record<string, any>): HTMLElement {
  const who = stop.by === "person" ? "you" : stop.by === "core" ? "the Core" : String(stop.by ?? "the Core");
  return h("p", { class: "inspector-stop" },
    h("strong", {}, `${stop.status === "failed" ? "Failed" : "Stopped"}, by ${who}`),
    stop.reason ? `: ${String(stop.reason)}` : "", stop.epoch !== undefined ? ` (epoch ${String(stop.epoch)})` : "");
}

function toolTarget(args: Record<string, any>): string {
  const clip = (s: string) => (s.length > 72 ? `${s.slice(0, 69)}…` : s);
  const sp = typeof args?.source_project === "string" ? args.source_project.trim() : "";
  const tp = typeof args?.target_project === "string" ? args.target_project.trim() : "";
  if (sp && tp) return clip(`${sp} → ${tp}`);
  const src = typeof args?.source === "string" ? args.source.trim() : "";
  if (src && tp) return clip(`${src} → ${tp}`);
  for (const key of ["path", "folder", "source", "file", "project", "note", "offering",
    "ticket_id", "run_id", "item_id", "target", "url", "handle", "commission_id", "name", "query"]) {
    const val = args?.[key];
    if (typeof val === "string" && val.trim()) return clip(val.trim());
  }
  if (Array.isArray(args?.item_ids) && args.item_ids.length) {
    const first = String(args.item_ids[0] ?? "").trim();
    if (first) return clip(args.item_ids.length === 1 ? first : `${first} +${args.item_ids.length - 1}`);
  }
  return "";
}

export function summarise(tool: string, r: Record<string, any>, openNote: (name: string) => void, effect = "write"): Node {
  if (r.error === "refused" || r.refused) return refusalView(r);
  if (r.error) return h("span", {}, `failed: ${r.detail ?? r.error}`);
  if (Array.isArray(r.results)) {
    const found = r.results.slice(0, 3).filter((x: any) => x.name);
    const frag = h("span", {}, `${r.results.length} result${r.results.length === 1 ? "" : "s"}`,
      r.verdict ? ` · ${r.verdict}` : "", found.length ? " · " : "");
    found.forEach((x: any, i: number) => {
      if (i) frag.append(", ");
      // A topic is a catalogue heading, not a note: linking "Unfiled" asked for /api/file?path=Unfiled
      // and got a 404 (release test run, 29 November).
      if (x.kind === "topic") frag.append(h("span", { class: "dim" }, `${x.name} (topic)`));
      else frag.append(link(x.fields?.path ?? x.name, x.name, openNote));
    });
    return frag;
  }
  if (r.promoted && typeof r.promoted === "string") return h("span", {}, "wrote ", link(r.promoted, pathName(r.promoted), openNote));
  if (r.staged && typeof r.staged === "string") return h("span", {}, `staged ${pathName(r.staged)}`);
  if (r.opened) return h("span", {}, `opened a thread (${(r.phases ?? []).join(" → ")})`);
  if (r.moved) return h("span", {}, `moved to ${PHASE_LABEL[r.moved] ?? r.moved}`);
  if (r.moved === false) return h("span", {}, "stayed: the phase is not finished");
  // close_session answers {closed: false, missing: [...]} (not an error): say so, never "done".
  if (r.closed === false) {
    const missing = Array.isArray(r.missing) ? r.missing.map((m: unknown) => String(m)).slice(0, 3) : [];
    return h("span", {}, "did not close", missing.length ? `: still needs ${missing.join("; ")}` : "");
  }
  if (r.question_id && r.answer !== undefined) return h("span", {}, `asked and answered: “${String(r.answer).slice(0, 80)}”`);
  if (r.needs_person || r.question_id) return h("span", {}, "asked you a question (see the plan)");
  if (tool === "get_note" && r.name) return h("span", {}, "read ", link(r.path ?? r.name, r.name, openNote));
  if (tool === "list_files" && typeof r.folder === "string") {
    const count = Array.isArray(r.entries) ? r.entries.length : 0;
    return h("span", {}, "listed ", h("code", {}, r.folder || "/"), ` (${count})`);
  }
  if (tool === "check_quote" && typeof r.source_path === "string") {
    return h("span", {}, r.card_only ? "summary card only, not citable: " : r.found ? "verified quote in " : "checked quote in ", h("code", {}, r.source_path));
  }
  // A project file's path is relative to the project folder, not the vault: no vault link, and
  // reading is not writing.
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
