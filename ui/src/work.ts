import type { Api } from "./api";
import { clear, h } from "./dom";

/** Shared ticket board. All decisions use the existing Core tools. */
export class WorkBoard {
  readonly el = h("section", {class:"work-host", "aria-label":"Work tickets"});
  private body = this.el;
  private version = 0;
  private detailRefresh: HTMLButtonElement | null = null;
  constructor(private api: Api, private onAdd: () => void = () => {}) {}
  dispose(): void { ++this.version; }
  private workNotice = h("span", {class:"dim", role:"status", "aria-live":"polite"});
  workChanged(): void {
    this.workNotice.textContent="Work updated. Refresh for the latest status.";
    if (this.detailRefresh) this.detailRefresh.disabled=false;
  }

  /** What was delivered, said plainly: a kept candidate is never presented as landed. */
  private static workDelivery(t: any): string {
    if (t.outcome === "landed") return "Landed";
    if (t.outcome === "candidate" && t.completion_target === "landed")
      return t.status === "completed" ? "Candidate only (not landed)" : "Candidate kept (not landed)";
    if (t.outcome === "candidate") return "Candidate ready (not landed)";
    if (t.outcome) return `Delivered: ${String(t.outcome).replace(/_/g," ")}`;
    return t.completion_target === "landed" ? "Not landed yet" : "Nothing delivered yet";
  }

  private static readonly workBlockers: Record<string,string> = {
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
    WORK_MODEL_IDENTITY: "A provider answered with a different model",
  };

  /** The reason in plain words, with the recorded code kept beside it. */
  private static workReason(t: any, brief = false): string {
    const reason = String(t.reason || "");
    const code = reason.match(/^(WORK_[A-Z_]+)/)?.[1] ?? "";
    const plain = WorkBoard.workBlockers[code];
    return plain ? brief ? plain : `${plain}. ${reason}` : reason;
  }

  /** The one thing to do next, from the ticket's status. */
  private static workNext(t: any): string {
    switch (t.status) {
      case "draft": return "Next: prepare the plan.";
      case "planning": return "Next: wait while the plan is prepared.";
      case "awaiting_approval": return "Next: read the plan, then approve it or edit the work.";
      case "queued": case "running": case "validating": return "Next: nothing; the work is running.";
      case "blocked": return t.approval
        ? "Next: resolve the blocker shown, then Resume (approval still stands)."
        : "Next: prepare the plan again; the earlier approval no longer applies.";
      case "failed": return "Next: the result was refused. Revise the work to try again; the evidence is kept.";
      case "completed": return t.outcome === "candidate"
        ? "Next: review the candidate commit and land it yourself if you accept it."
        : "Next: nothing; the work is finished.";
      case "cancelled": return "Next: nothing; the work was cancelled.";
      default: return "";
    }
  }

  async load(): Promise<void> {
    const version = ++this.version;
    this.detailRefresh = null;
    this.workNotice.textContent="";
    clear(this.body, h("p", {class:"pad", role:"status"}, "Loading work…"));
    try {
      const rows: any[] = [];
      let after = "", integrity = "";
      do {
        const out = await this.api.tool("work_list", {after, limit:100});
        if (out.error) throw new Error(out.detail || out.error);
        rows.push(...out.tickets); after = out.next_cursor;
        integrity = out.integrity || integrity;
      } while (after && version === this.version);
      if (version !== this.version) return;
      const groups: [string, string[]][] = [
        ["Planning", ["draft","planning"]], ["Awaiting approval", ["awaiting_approval"]],
        ["Active", ["queued","running","validating"]],
        ["Needs attention", ["blocked"]], ["Finished", ["completed","failed","cancelled"]],
      ];
      const reconcileError = h("p", {class:"error", role:"alert"});
      const reconcile = async () => {
        if (!confirm("Reconcile the work records? A damaged tail is set aside (kept, not deleted). "+
          "After a restored or copied library, approvals are withdrawn and each ticket needs a fresh decision.")) return;
        const out = await this.api.tool("work_reconcile", {reason:`Reconciled from the Work board: ${integrity}`});
        if (out.error) reconcileError.textContent = out.detail || out.error;
        else if (version === this.version) await this.load();
      };
      clear(this.body, h("div", {class:"pad work-board"},
        integrity ? h("div", {class:"work-integrity", role:"alert"},
          h("p", {}, h("strong", {}, "Work records need reconciliation. "),
            "Tickets can be read, but no work can change or run until this is resolved."),
          h("p", {class:"dim"}, integrity),
          h("button", {onclick:()=>void reconcile()}, "Reconcile work records"), reconcileError) : null,
        h("div", {class:"work-toolbar"}, this.workNotice,
          h("p", {class:"dim"}, "Ask Librarian to create a ticket. Open a tile to review its plan, progress or result."),
          h("button", {class:"ghost", onclick:()=>void this.load()}, "Refresh")),
        !rows.length ? h("p", {class:"dim"}, "No work tickets in this library.") : null,
        h("div", {class:"work-columns"}, groups.map(([title, states]) => {
          const tickets = rows.filter(t=>states.includes(t.status));
          return h("section", {class:"work-column", "aria-label":title},
            h("div", {class:"work-column-head"},
              h("h3", {}, title, h("span", {class:"work-count"}, String(tickets.length))),
              h("button", {class:"work-add", type:"button", title:"Ask Librarian to create a ticket",
                "aria-label":"Create a work ticket", onclick:()=>this.onAdd()}, "+")),
            !tickets.length ? h("p", {class:"work-empty"}, "No tickets") : null,
            tickets.map(t=>h("button", {
              class:"work-card", "data-status":t.status, onclick:()=>void this.openWork(t.id)},
              h("strong", {}, t.objective), h("span", {}, `${t.type.replace(/_/g," ")} · ${t.owner}`),
              h("small", {class:"work-status"}, String(t.status).replace(/_/g," ")),
              h("span", {class:"dim"}, `Target: ${t.completion_target.replace(/_/g," ")}`),
              h("span", {class:"work-label"}, WorkBoard.workDelivery(t)),
              t.reason ? h("small", {class:"work-card-reason"}, WorkBoard.workReason(t, true)) : null,
              h("small", {class:"dim"}, WorkBoard.workNext(t)))));
        }))));
    } catch (error) {
      if (version === this.version) clear(this.body, h("div", {class:"pad"},
        h("p", {class:"error", role:"alert"}, `Work could not be loaded: ${(error as Error).message}`),
        h("button", {onclick:()=>void this.load()}, "Retry")));
    }
  }

  private async openWork(id: string): Promise<void> {
    const version = ++this.version;
    this.detailRefresh = null;
    this.workNotice.textContent="";
    try {
      const ticket = await this.api.tool("work_get", {ticket_id:id});
      if (ticket.error) throw new Error(ticket.detail || ticket.error);
      if (version !== this.version) return;
      const errorBox = h("p", {class:"error", role:"alert"});
      const actions = h("div", {class:"work-toolbar"});
      const perform = async (name: string, args: Record<string,unknown> = {}) => {
        actions.querySelectorAll("button").forEach(b=>b.disabled=true);
        try {
          const out = await this.api.tool(name, {ticket_id:id, version:ticket.version,
            request_key:crypto.randomUUID(), ...args});
          if (out.error) throw new Error(out.detail || out.error);
          if (version === this.version) await this.load();
        } catch (error) {
          errorBox.textContent = `${(error as Error).message} Refresh this ticket before deciding again.`;
          if (this.detailRefresh) this.detailRefresh.disabled = false;
        }
      };
      if (["draft","planning","blocked"].includes(ticket.status) && !ticket.approval)
        actions.append(h("button", {onclick:()=>void perform("work_prepare")}, "Prepare plan"));
      const approve = h("button", {disabled:true, onclick:()=>void perform("work_approve", {
        proposal_sha256:ticket.proposal?.sha256})}, "Approve and run") as HTMLButtonElement;
      if (ticket.status === "awaiting_approval") actions.append(approve);
      if (ticket.status === "blocked" && ticket.approval) {
        const unsettled = (ticket.attempts ?? []).filter((a:{status:string}) =>
          a.status === "reserved" || a.status === "uncertain");
        if (unsettled.length) {
          const form = h("section", {}, h("h3", {}, "Reconcile interrupted attempts"),
            h("p", {}, "Enter a receipt reference or describe how you verified delivery and cost before resuming."));
          const rows = unsettled.map((attempt:{id:string; status:string; reservation_usd:number}) => {
            const cost = h("input", {type:"number", min:"0", step:"any"}) as HTMLInputElement;
            const disposition = h("select", {onchange: () => {
              if (disposition.value === "not_sent") { cost.value = "0"; cost.disabled = true; }
              else { cost.disabled = false; }
            }},
              h("option", {value:""}, "Select disposition"),
              h("option", {value:"not_sent"}, "Confirmed never sent"),
              h("option", {value:"settled"}, "Provider cost confirmed")) as HTMLSelectElement;
            const evidence = h("textarea", {maxlength:4000}) as HTMLTextAreaElement;
            form.append(h("fieldset", {},
              h("legend", {}, `${attempt.id} · ${attempt.status} · $ ${attempt.reservation_usd} reserved`),
              h("label", {}, "Disposition ", disposition),
              h("label", {}, "Settled cost (USD) ", cost),
              h("label", {}, "Evidence ", evidence)));
            return {attempt, disposition, cost, evidence};
          });
          const reconcile = h("button", {onclick: async () => {
            if (rows.some((r:{disposition:HTMLSelectElement; cost:HTMLInputElement; evidence:HTMLTextAreaElement}) =>
              !r.disposition.value || !r.evidence.value.trim()
              || (r.disposition.value === "settled" &&
                  (!Number.isFinite(r.cost.valueAsNumber) || r.cost.valueAsNumber < 0)))) {
              errorBox.textContent = "Enter a disposition, evidence and any confirmed cost for every attempt.";
              return;
            }
            actions.querySelectorAll("button").forEach(b=>b.disabled=true);
            try {
              const reconciliation = [];
              for (const row of rows) {
                const out = await this.api.tool("work_reconciliation_evidence", {
                  ticket_id:id, version:ticket.version, attempt_id:row.attempt.id,
                  evidence_text:row.evidence.value});
                if (out.error) throw new Error(out.detail || out.error);
                if (version !== this.version) return;
                reconciliation.push({attempt_id:row.attempt.id, disposition:row.disposition.value,
                  cost_usd:row.disposition.value === "not_sent" ? 0 : row.cost.valueAsNumber,
                  evidence:out.evidence});
              }
              await perform("work_resume", {resolution:"Reconciled all interrupted attempts", reconciliation});
            } catch (error) {
              errorBox.textContent = (error as Error).message;
              if (version === this.version) {
                actions.querySelectorAll("button").forEach(b=>b.disabled=false);
                if (this.detailRefresh) this.detailRefresh.disabled = false;
              }
            }
          }}, "Reconcile and resume");
          form.append(reconcile);
          actions.append(form);
        } else {
          actions.append(h("button", {onclick:()=>void perform("work_resume",
            {resolution:"Resolved the displayed blocker"})}, "Resume"));
        }
      }
      if (!["completed","cancelled","failed"].includes(ticket.status))
        actions.append(h("button", {class:"ghost", onclick:()=>void perform("work_cancel", {reason:"Cancelled from Work"})}, "Cancel"));
      const refreshTicket = h("button", {class:"ghost", disabled:true,
        onclick:()=>void this.openWork(id)}, "Refresh ticket") as HTMLButtonElement;
      this.detailRefresh = refreshTicket;
      const plan = h("pre", {class:"work-evidence"});
      const result = h("div", {});
      const readinessProblems = ticket.readiness?.problems ?? [];
      const roleReadiness = readinessProblems.length
        ? h("section", {}, h("h3", {}, "Recorded role readiness"),
          h("ul", {}, readinessProblems.map((problem:string)=>h("li", {}, problem))))
        : null;
      clear(this.body, h("div", {class:"pad"},
        h("div", {class:"work-toolbar"},
          h("button", {class:"ghost", onclick:()=>void this.load()}, "← All work"),
          this.workNotice, refreshTicket),
        h("h2", {}, ticket.spec.objective),
        h("p", {}, `${ticket.status.replace(/_/g," ")} · owner ${ticket.spec.owner} · target ${ticket.spec.completion_target}`),
        h("p", {}, h("span", {class:"work-label"}, WorkBoard.workDelivery({...ticket, completion_target:ticket.spec.completion_target})),
          ticket.candidate ? h("span", {class:"dim"}, ` commit ${String(ticket.candidate).slice(0,12)}`) : null),
        ticket.reason ? h("p", {role:"status"}, WorkBoard.workReason(ticket)) : null,
        roleReadiness,
        h("p", {class:"dim"}, WorkBoard.workNext(ticket)),
        h("h3", {}, "Acceptance"), h("ul", {}, ticket.spec.acceptance.map((s:string)=>h("li", {}, s))),
        h("p", {}, `Budget $${ticket.spec.budget.usd}; recorded spend $${Number(ticket.usage.spent_usd).toFixed(4)}; `+
          `$${Number(ticket.usage.reserved_usd).toFixed(4)} reserved. Calls ${ticket.usage.calls}/${ticket.spec.budget.calls}.`),
        ticket.proposal ? h("section", {}, h("h3", {}, "Plan to approve"), plan) : null,
        actions, errorBox, result));
      const preview = async (reference:string, target:HTMLElement) => {
        let offset=0, text="";
        do {
          const out=await this.api.tool("read_result", {handle:reference, offset, max_chars:20000});
          if (out.error) throw new Error(out.detail || out.error);
          if (version !== this.version) return false;
          text+=out.text;
          if (out.complete) {
            const value=JSON.parse(text);
            target.textContent=value.plan ?? JSON.stringify(value,null,2);
            return true;
          }
          offset=out.next_offset;
        } while (text.length<2000000);
        target.textContent="This artifact is too large to display here; retrieve its bounded sections through agent tools.";
        return false;
      };
      if (ticket.proposal) approve.disabled=!(await preview(ticket.proposal.reference,plan));
      for (const [label, reference] of [["Context and source coverage",ticket.context],["Completion evidence",ticket.result]]) {
        if (!reference) continue;
        result.append(h("button", {class:"ghost", onclick:()=>{
          const pre=h("pre",{class:"work-evidence"}); result.append(pre);
          void preview(reference,pre).catch(e=>errorBox.textContent=e.message);
        }},label));
      }
    } catch (error) {
      if (version === this.version) clear(this.body, h("p", {class:"error", role:"alert"}, (error as Error).message));
    }
  }

}
