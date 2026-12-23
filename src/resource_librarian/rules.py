"""Every rule the system enforces, stated once.

V1 stated some of its rules in four places: a docstring, the Design
Specification, an agent prompt and a test. This module is the one place. Code
refuses by raising `Refusal` with a code from `RULES`, and the documentation
page is generated from the same table, so the statement a reader sees and the
statement the code enforces cannot drift apart.

A refusal names the rule that refused and says what to do instead. A generic
error tells the caller nothing about what to change; a named one produces a
decision.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    code: str
    group: str
    statement: str


_RULES = [
    Rule("WORK_ARTIFACT_ACCESS", "access", "A saved work artifact can be reopened only while its source reads remain permitted and current."),
    Rule("SOURCE_REVIEW_REQUIRED", "truth", "The user decides an explicitly uncertain source judgment; reading and enrichment remain available."),
    Rule("SOURCE_REVIEW_STALE", "truth", "Changed source evidence requires a fresh user judgment."),
    Rule("RESEARCH_VERDICT_HELD", "truth",
         "An offering's verdict must preserve the conditions of its independently reviewed source evidence."),
    Rule("REVIEW_RECEIPT_REQUIRED", "truth", "Offering promotion needs a Core verification receipt or a current actual person decision for a legacy draft."),
    Rule("REVIEW_RECEIPT_STALE", "truth", "Changed draft bytes, source evidence or reviewer assignment invalidate the offering verification."),
    Rule("REVIEW_RECEIPT_SCOPE", "truth", "A verification receipt applies only to its exact staged offering and session."),
    Rule("REVIEW_RECEIPT_INVALID", "truth", "Only a complete independently reviewed Core record can authorize verified offering promotion."),
    Rule("REVIEW_RECEIPT_CHALLENGED", "truth", "A challenged offering needs the person's explicit decision."),
    # --- truth and evidence ------------------------------------------------
    Rule("MARKDOWN_IS_TRUTH", "truth",
         "Notes are authoritative. Everything under .librarian/ is derived and "
         "can be deleted and rebuilt; a conflict resolves to the note."),
    Rule("EVIDENCE_REQUIRED", "truth",
         "No factual field is written without a fetched source. 'Unknown' is a "
         "valid value; a plausible guess is not."),
    Rule("EVIDENCE_IS_NEVER_EDITED", "truth",
         "Evidence is kept exactly as it was fetched. A new fetch is a new "
         "record; an old one is never rewritten."),
    Rule("EVIDENCE_QUOTE_VERIFIED", "truth",
         "Every claim in an offering carries a quote: the exact text it rests "
         "on, found in the cited Source, its evidence, or the project file. A quote that "
         "cannot be found refuses the whole draft."),
    Rule("ORACLE_UNAVAILABLE", "truth",
         "Claim review requires an independent qualified Oracle distinct from the Lead; "
         "no Clerk fallback is permitted. Assign an independent Oracle and retry."),
    Rule("CLAIM_REVIEW_HELD", "truth",
         "One or more claims could not complete independent Oracle review and are held "
         "unstaged for review (held_claim ticket opened)."),
    Rule("REVIEW_CHALLENGED", "truth",
         "Where a library turns review on, a claim a reviewer found unsupported - with the "
         "passage's own words to show it - goes back to the lead model: revise it, or keep "
         "it with a rebuttal. A kept, challenged claim is shown with the challenge, and only "
         "a person promotes the offering that holds it."),
    Rule("TRIMMED_TEXT_REWRITTEN", "truth",
         "Text the conversation shows trimmed (it ends '... [N chars]') is a marker, not "
         "content: a write that carries it is refused and must be sent again in full."),
    Rule("RUN_BEFORE_CLAIM", "truth",
         "A capability is not reported as available until it has produced a "
         "result, an answer or a recorded refusal on this install."),
    Rule("REFERENCE_UNRESOLVED", "truth",
         "A cited result returns the exact bytes it was cited for, read again under the "
         "reader's current access, or says why it cannot: changed, missing, expired, "
         "forbidden, withdrawn, unavailable or unknown. Different bytes are never returned "
         "in its place."),
    # --- framing -----------------------------------------------------------
    Rule("DATA_IS_UNFRAMED", "framing",
         "What a source contains and says is recorded with no knowledge of any "
         "project, need or session. Framing enters only at the knowledge layer."),
    Rule("OPEN_ANALYSIS_STRICT_RETURN", "framing",
         "A model describing a source gets one chunk and one question, and its "
         "answer must match a closed shape or it is refused."),
    Rule("INTERPRETATION_IS_NOT_MACHINE_WORK", "framing",
         "The sentence a reader acts on (Bottom Line, What It Solves) is written "
         "by a person unless the vault's promotion setting says otherwise, and "
         "is never drafted by a model that can see the project."),
    Rule("LOCATE_DO_NOT_ADJUDICATE", "framing",
         "The catalogue identifies and describes; the user decides. A signal "
         "may lower a rank when it predicts irrelevance, never hide a source "
         "because of a use nobody stated."),
    Rule("POSTURE_DECIDES_CONSEQUENCE", "framing",
         "A licence is recorded as read. What it costs is read from the vault's "
         "distribution posture, not from the classifier."),
    # --- search ------------------------------------------------------------
    Rule("CONSTRAINTS_ELIMINATE", "search",
         "A stated constraint removes candidates; it never merely re-ranks them."),
    Rule("READS_NEVER_CALL_A_GENERATIVE_MODEL", "search",
         "Search can only return things that exist. No generative model stands "
         "between a query and the index."),
    Rule("EVERY_RESULT_SAYS_WHY", "search",
         "Every result carries a reason assembled from what matched, never "
         "generated."),
    Rule("CORPUS_SCOPE", "search",
         "When a brief defines a corpus scope, candidates and citations must come from "
         "that corpus only."),
    Rule("CODE_GRAPH_UNAVAILABLE", "search",
         "A repository-code placement is not claimed unless the library's own Geo-Grapher "
         "can resolve its exact code entity. State the placement as a gap and open a ticket."),
    Rule("CODE_ENTITY_UNVERIFIED", "truth",
         "A repository-code placement must name the exact returned entity and quote its "
         "source chunk at a revisioned file and line locator; otherwise state a gap."),
    Rule("CODE_ENTITY_NOT_OBSERVED", "truth",
         "A code citation must be returned by Geo-Grapher in this library and session."),
    Rule("CODE_ENTITY_QUOTE_REQUIRED", "truth",
         "A code citation needs a bounded quote from its repository source."),
    Rule("CODE_ENTITY_STALE", "truth",
         "Re-read a code citation before using it if its repository revision or file has changed."),
    Rule("CANDIDATE_OTHER_BRIEF", "search",
         "A candidate decision is made in the brief that owns that candidate."),
    Rule("RESEARCH_GAP_ONLY", "truth",
         "When no claim remains verifiable, keep the stated research gap and ticket; do not "
         "stage an unsupported offering."),
    Rule("RANKING_UNBENCHMARKED", "search",
         "A ranking candidate becomes the active policy only after its offline benchmark "
         "is recorded, so the person selects it on evidence. Run ranking_benchmark first; "
         "nothing was changed."),
    # --- vocabulary --------------------------------------------------------
    Rule("NO_SCHEMA_DRIFT", "vocabulary",
         "Note shapes, axes and axis values change only by editing the vault's "
         "About notes. Growth goes through proposals a person accepts."),
    Rule("BRIEF_REQUIRED", "vocabulary",
         "A research request must state at least one disqualifier: what a "
         "candidate must not assume, require or depend on."),
    Rule("UNIQUE_NOTE_NAMES", "vocabulary",
         "A note name is unique across the whole vault, whatever its folder."),
    # --- failure -----------------------------------------------------------
    Rule("FAILURE_MUST_BE_LOUD", "failure",
         "An operation that can fail must be unable to fail silently."),
    Rule("ARCHIVE_RECOVERY_CONFLICT", "failure",
         "An archive retry must preserve both files if the source or destination changed."),
    Rule("DOCUMENT_ACTIVE", "failure",
         "Librarian never replaces a note while a connected editor reports it focused and dirty; "
         "the affected operation waits for a document-level person decision."),
    Rule("REVISION_REQUIRED", "failure",
         "A write that replaces an existing note brings the revision its caller read (get_note "
         "returns it; every write returns the next one), so a change made since is never "
         "overwritten. A new note needs none."),
    Rule("REVISION_REFUSED", "failure",
         "A revision is bound to one note, the session and caller that read it, and the Core "
         "that issued it; one issued for anything else authorises nothing. Read the note again."),
    Rule("PINNED_REVISION_REQUIRED", "failure",
         "Capability extraction and execution use a catalogued source at a pinned revision; "
         "an unpinned current branch is not treated as reproducible evidence."),
    Rule("THRESHOLD_CARRIES_ITS_DISTRIBUTION", "failure",
         "A corpus-relative constant ships with the function that re-derives it."),
    # --- sessions ----------------------------------------------------------
    Rule("PHASE_GATE", "sessions",
         "Inside a session, a write is refused outside the phase that unlocks it. "
         "Reads are never gated."),
    Rule("BUDGET_SPENT", "sessions",
         "A phase's call budget is spent: advance, park the session, or ask the person."),
    Rule("SESSION_REQUIRED", "sessions",
         "The operation needs an open session. open_session starts one; resume_session "
         "reopens a parked or closed one."),
    Rule("CONTRACT_SCOPE", "sessions",
         "While an audited contract executes, each call must be an operation the contract "
         "allows, on its targets, within the size limit, and not a repeat of a write that "
         "already succeeded. Nothing was done."),
    Rule("PROJECTION_DOES_NOT_FIT", "sessions",
         "A contract is admitted only from a Manager view that fits its budget whole: no "
         "constraint is cut to fit. Split or narrow the requirements, then view the "
         "session again. Nothing was admitted."),
    Rule("COMPOSITION_REFUSED", "sessions",
         "Calls that are each allowed must not combine into one the contract does not allow: "
         "after untrusted input, a contract may only read and stage drafts for the person. "
         "Nothing was done."),
    Rule("AUDIT_EVENT_INVALID", "sessions",
         "An audited session's event must follow from the state before it: known "
         "requirements and contracts, the current epoch, a person's own revision, and an "
         "exact or bounded pass for every predicate before verified. Nothing was written."),
    Rule("PROJECT_ACCESS_OFF", "sessions",
         "A project's own files are read only where a person allowed it: project access on "
         "for this library, and the folder added in Settings -> Projects. The model never "
         "names a project path; nothing was read."),
    Rule("PROJECT_WRITES_OFF", "sessions",
         "Reading a project is not editing it: edits are allowed per folder by a person, "
         "separately from project access, and every applied edit is asked for. Nothing was "
         "changed."),
    Rule('FOLDER_READ_ONLY', 'sessions',
         'Accepted third-party, research and data folders are read-only. Attached sources '
         'are always read-only; only an explicit accepted child purpose can override an internal folder decision.'),
    Rule("CANVAS_CONFLICT", "boundaries",
         "A canvas is written only through a preview: nothing is merged into a canvas a person "
         "drew, a malformed canvas is never replaced, and a commit is refused if the file "
         "changed since its preview. Nothing was written; preview again."),
    Rule("PERMISSION_DENIED", "sessions",
         "A person, the tool's own setting or the permission mode denied this action; "
         "nothing was done. The refusal's message says which: 'denied by a person' is a "
         "person's answer to this one request, not the mode. A person denying "
         "promote_offering declines that offering: it stays in Staging for the person, "
         "and is not asked for again. Plan mode proposes and never writes."),
    Rule("GRAPH_UNAVAILABLE", "sessions",
         "A paper graph's citation ('<graph-label>/doc:N') is resolved by this library's own "
         "Geo-Grapher; it is not connected now, so nothing was recorded. Cite the paper's "
         "Source note by name instead, or try again once Geo-Grapher is running."),
    Rule("PERMISSION_UNANSWERED", "sessions",
         "A permission request waited for a person and nobody answered. The session is "
         "parked; silence is never approval."),
    Rule("PERSON_CONFIRMS", "sessions",
         "Writes the vault reserves for a person (promotion under `promotion.mode = "
         "\"person\"`, closing a session's offering) wait for a person's answer to a "
         "recorded question; the surface routes it to the person, never to the model."),
    Rule("LABEL_FROM_FOLDER", "sessions",
         "A file under a reviewed folder takes its authorship label from that folder's decision. "
         "Change the folder card (purpose or authorship), not the file."),
    Rule("LENS_LIMIT", "sessions",
         "A thread holds at most three adopted lenses: each is an instruction in every "
         "later prompt. Drop one before adopting another."),
    Rule("REWIND_BLOCKED", "sessions",
         "A message is rewound to only when nothing after it has written to the vault; "
         "rewinding past a write would silently discard it. Branch instead, or accept the "
         "write."),
    Rule("MESSAGE_NOT_FOUND", "sessions",
         "rewind_session and branch_session act on a message index this thread actually "
         "has, counted from the messages a resumed thread would show."),
    # --- boundaries --------------------------------------------------------
    Rule("CLOSED_ACTION_REGISTRY", "boundaries",
         "Only registered tools run. An unregistered name is an error; a blocked "
         "agent reports the gap rather than writing a script."),
    Rule("TIER_REFUSED", "boundaries",
         "A tool outside the caller's tier is refused by name, with the tier "
         "that grants it."),
    Rule("TOOL_BUNDLE_REFUSED", "boundaries",
         "An agent may invoke only the task-sized tool bundle Core offered for "
         "that turn. An audited, person-approved macro is the sole expansion "
         "path; a hidden or replayed tool call never broadens the agent's surface."),
    Rule("EXECUTION_SANDBOX_ONLY", "boundaries",
         "Code the librarian labels isolated runs only in a fresh Docker container: no network, "
         "credentials or vault bind mount, a read-only source and controlled output volume. A "
         "person may explicitly choose a source-bound non_isolated_host_exec fallback, but it is "
         "never called sandboxed or network-isolated and may have network/loopback access. "
         "Agents never start either execution mode; anything that lands is never run, imported "
         "or moved by the app automatically."),
    Rule("NO_ARBITRARY_SHELL", "boundaries",  # code a model writes runs only in the sandbox
         "No command line is built from model output. Models emit parameters; "
         "code builds commands."),
    Rule("STAGING_BEFORE_VAULT", "boundaries",
         "Machine-produced notes are staged first and promoted by the vault's "
         "promotion rule."),
    Rule("SENSITIVITY_REVIEW", "boundaries",
         "Dual-use material goes to a person for review and is never promoted "
         "automatically, whatever the promotion setting."),
    Rule("OBSERVER_WITHOUT_ACTUATION", "boundaries",
         "The librarian reads projects and never writes into a project's repository, except "
         "through project_edit: in a folder where a person allowed edits, one asked-for, "
         "diffed, logged and backed-up change at a time. It never runs a project's code."),
    Rule("SWEEP_GATED", "boundaries",
         "An unattended sweep waits until the vault's retrieval has passed its own eval "
         "and a person has read the previous cohort: volume into unproven search hides "
         "the problem instead of exposing it."),
    Rule("ORCHESTRATION_CONTEXT", "boundaries",
         "An audited orchestrator runs outside the vault writer; its individual mutations "
         "still pass the registry and writer, and no permission wait holds the writer."),
    Rule("POST_WRITE_CONTEXT", "boundaries",
         "A mutation with bounded follow-up work runs outside an existing vault-writer "
         "operation, so provider or encoder IO cannot retain the sole writer."),
    Rule("THIRD_PARTY_ROUTE_REQUIRED", "boundaries",
         "Agents locate third-party or unclassified material through catalogue, graph "
         "and bounded sections, then check original pages. One raw read needs a scoped "
         "person grant for tier 1 or 2; reading is not canonical publication."),
    Rule("READ_ROUTE_REQUIRED", "boundaries",
         "A bounded read uses the actual route's declared context window minus its "
         "measured prompt, visible output and reasoning reserve; an unknown window is not a large budget."),
    Rule("TASK_OUTPUT_TOO_LARGE", "boundaries",
         "A task is split before dispatch if its expected visible output exceeds the "
         "bound route's output allocation, independently of its input window."),
    Rule("CORE_REQUIRED", "boundaries",
         "Serving calls reach a vault through its owning Librarian Core; a missing or "
         "foreign Core index is never permission to open SQLite directly. MCP never "
         "opens the vault, index or writer itself. Reconnect to this vault's Core "
         "(or start it from the tray); standalone library scripts must explicitly "
         "choose offline access."),
    Rule("VAULT_EXISTS", "boundaries",
         "A folder that is already a vault is never initialised again."),
    Rule("VAULT_REQUIRED", "boundaries",
         "The operation needs a vault. Run `init` to create one, or point at an "
         "existing vault."),
    Rule("ADOPTION_STOPPED", "boundaries",
         "A folder is adopted or attached only when its survey allows it: an unrelated "
         ".librarian, a folder overlapping the library, or another survey stop halts it. "
         "Nothing was written."),
    Rule("ATTACHMENT_NOT_FOUND", "boundaries",
         "Detach selects an existing unique read-only attachment by its recorded path."),
    Rule("DETACH_PLAN_STALE", "boundaries",
         "A changed content-root manifest requires a new detachment preview."),
    Rule("VAULT_IN_USE", "boundaries",
         "An offline vault mutation requires the same exclusive lease used by Core."),
    Rule("ADOPTION_PLAN_STALE", "boundaries",
         "An adoption or attachment applies only to the folder its plan surveyed. The "
         "survey fingerprint changed, so nothing was written: survey it again."),
    # --- stage contracts (M1b, standard/stages.yaml) -------------------------------------------------
    Rule("STAGE_TOOL_REFUSED", "boundaries",
         "A batch stage calls only the tools its contract declares (standard/stages.yaml). The "
         "call was refused; declare the tool on the stage that needs it, after review."),
    Rule("SOURCE_NOT_ENRICHED", "boundaries",
         "An agent accepts a source only once the batch has read it (enriched or partial). "
         "Approve it for the batch; accepting it as captured is a person's explicit choice, "
         "with its coverage on the note."),
    # --- scoped, person-issued authority for overseen runs (M2 / Track C) -------------------------
    Rule("COMMISSION_PERSON_REQUIRED", "boundaries",
         "Only the person's explicit Core call can issue or revoke a commission."),
    Rule("COMMISSION_INVALID", "boundaries",
         "A commissioned action carries a valid Core-issued capability. Caller-supplied names do not grant authority."),
    Rule("COMMISSION_REVOKED", "boundaries",
         "A revoked commission authorizes no further actions."),
    Rule("COMMISSION_EXPIRED", "boundaries",
         "A commission authorizes work only before its valid expiry."),
    Rule("COMMISSION_SCOPE", "boundaries",
         "A commission is bound to the library for which the person granted it."),
    Rule("COMMISSION_CALLER", "boundaries",
         "A commission is bound to the transport surface the person selected."),
    Rule("COMMISSION_SESSION", "boundaries",
         "A commission is bound to one Core session; it cannot be replayed in another."),
    Rule("COMMISSION_PROCESS", "boundaries",
         "A commission authorizes only its pinned process."),
    Rule("COMMISSION_STALE", "boundaries",
         "A commissioned process must still match its manifest and action implementation digests."),
    Rule("COMMISSION_INPUTS", "boundaries",
         "A commission authorizes only its exact normalized input digest."),
    Rule("COMMISSION_FOLDER", "boundaries",
         "A folder-scoped commission authorizes only its canonical folder root."),
    Rule("COMMISSION_RESERVED_DECISION", "boundaries",
         "Sensitivity reviews, promotion-mode changes and other reserved decisions remain with the Owner."),
    Rule("COMMISSION_DECISION", "boundaries",
         "A commission authorizes only the explicit delegable decisions the person granted."),
    Rule("COMMISSION_TOOL", "boundaries",
         "A commission authorizes only the tools in its pinned manifest."),
    Rule("COMMISSION_STEP_BUDGET", "boundaries",
         "A commissioned run stops when its person-approved step budget is exhausted."),
    Rule("COMMISSION_SPEND", "boundaries",
         "A commissioned run stops before it exceeds its person-approved spend ceiling."),
    Rule("COMMISSION_STATUS", "boundaries",
         "A commissioned run can be handed over only once while its commission is active."),
    Rule("COMMISSION_QUESTION_STALE", "boundaries",
         "A consolidated answer applies only to the current set of sources ready for acceptance."),
    Rule("COMMISSION_NO_DELEGABLE_DECISIONS", "boundaries",
         "A commission cannot be handed over as complete when it has no eligible source decisions."),
    # --- an external project's application record (M1a) ---------------------------
    Rule("APPLICATION_SOURCES_REQUIRED", "sessions",
         "An application record cites at least one catalogued source it used. If the library held "
         "nothing used, say so with update_plan(no_application=reason) and queue the leads."),
    Rule("APPLICATION_SOURCE_UNKNOWN", "sessions",
         "An application cites only notes the library holds; a source it does not hold goes in "
         "unresolved_sources, where it is queued for intake."),
    # --- folder review (M1a, 2026-11-26): the same codes on the Web UI, the API and MCP ---------
    Rule("FOLDER_REFERENCE", "folders",
         "Folder review needs a folder: name the folder to survey."),
    Rule("FOLDER_SURVEY_INCOMPLETE", "folders",
         "A folder is reviewed only after its survey has no unresolved stops: resolve them "
         "and survey again."),
    Rule("FOLDER_STALE", "folders",
         "A folder decision applies only to the folder as it was surveyed. It, or another "
         "accepted folder, changed since: survey and review it again. Nothing was applied."),
    Rule("FOLDER_BATCH", "folders",
         "A folder batch approves 1-100 distinct waiting cards with unambiguous "
         "classifications; an ambiguous card is reviewed on its own."),
    Rule("FOLDER_PURPOSE", "folders",
         "A folder decision names one of the listed purposes."),
    Rule("FOLDER_AUTHORSHIP", "folders",
         "A purpose that fixes authorship keeps it; data and logs or transcripts need an "
         "explicit authorship."),
    Rule("FOLDER_GRAPH", "folders",
         "A folder decision names the graph its group is applied to, from the allowed labels."),
    Rule("FOLDER_DESCRIPTION", "folders",
         "A folder's description is at most 400 characters."),
    Rule("FOLDER_PROVENANCE", "folders",
         "A folder's description may not contradict its own inventory."),
    Rule("FOLDER_SENSITIVITY", "folders",
         "A folder's description is used only once its sensitivity review is complete."),
    Rule("FOLDER_DRAFT_DISABLED", "folders",
         "A model drafts a folder's description only after the owner approves a qualified "
         "Clerk assignment for it."),
    Rule("FOLDER_DRAFT_FAILED", "folders",
         "The Clerk's folder draft did not complete; nothing was stored. Retry or describe "
         "the folder yourself."),
    Rule("FOLDER_SOURCES", "folders",
         "Only an accepted third-party, research-docs or own-docs folder's documents become "
         "Sources, within the chosen file scope, 1-500 per call; other own content is indexed "
         "whole."),
    Rule("SHARED_SURVEY_MISMATCH", "folders",
         "The Librarian and Geo-Grapher must plan from the same survey; survey again."),
    Rule("SPEND_APPROVAL_REQUIRED", "folders",
         "A model call that spends needs approved spend for this request (approve_spend)."),
    Rule("CLERK_UNAVAILABLE", "folders",
         "No qualified Clerk is assigned for this library, so nothing was drafted."),
    Rule("PROMOTION_MODE", "folders",
         "Accepting folders by policy needs the library's promotion mode set to agent, "
         "which only the owner sets."),
    Rule("GEOGRAPHER_CONFIGURATION", "folders",
         "Applying a folder group needs Geo-Grapher enabled at its pinned version."),
    Rule("GEOGRAPHER_TIMEOUT", "folders",
         "Geo-Grapher did not finish in time; nothing was recorded as applied."),
    Rule("GEOGRAPHER_CALL_FAILED", "folders",
         "Geo-Grapher's call failed; see its local diagnostic log. Nothing was recorded as "
         "applied."),
    Rule("GEOGRAPHER_VERSION_MISMATCH", "folders",
         "Geo-Grapher is not the pinned version; install the pinned wheel."),
]

RULES: dict[str, Rule] = {rule.code: rule for rule in _RULES}


class Refusal(Exception):
    """A decision, not a crash: which rule refused, and what to do instead."""

    def __init__(self, code: str, detail: str, extra: dict | None = None):
        if code not in RULES:
            raise KeyError(f"unknown rule code {code!r}")
        self.code = code
        self.detail = detail
        self.extra = dict(extra or {})
        super().__init__(f"{code}: {detail}")

    def to_dict(self) -> dict:
        return {"refused": self.code, "rule": RULES[self.code].statement,
                "detail": self.detail, **self.extra}


def render_markdown() -> str:
    """The rules page, generated from the table above so it cannot drift."""
    lines = ["# Rules", "", "Generated from `rules.py`. Edit the code, not this page.", ""]
    for group in dict.fromkeys(rule.group for rule in _RULES):
        lines += [f"## {group.capitalize()}", "", "| Code | Rule |", "| --- | --- |"]
        lines += [f"| `{r.code}` | {r.statement} |" for r in _RULES if r.group == group]
        lines.append("")
    return "\n".join(lines)
