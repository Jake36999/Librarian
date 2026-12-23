"""Session tools: open a thread, walk its phases, and write what it produced.

Every tool here runs inside a session (`ctx.session`) except `open_session`,
`resume_session` and `list_sessions`. The registry's session hooks gate the
writes by phase and attach the envelope, so these functions only do the work.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from .. import agenda as _agenda, clerk, graph_evidence, notes, registry, scribe
from .. import intake as _intake
from ..coordination import atomic_write_text, on_writer_thread
from ..evidence import EvidenceStore
from ..graph_evidence import (
    find_read_staged,
    is_handle,
    is_read_unaccepted,
    note_for,
    resolve as resolve_graph_handle,
    staged_classification,
)
from ..registry import PERSON_WAIT, REGISTRY, Card, Context, tool
from ..revisions import WriteIntent
from ..rules import Refusal
from ..search import Constraints, search, terms_from
from ..session import (
    PURPOSES,
    SessionStore,
    after_call,
    authorize_call,
    before_call,
    compile_research_manifest,
    normalize_corpus,
)
from ..vault import jsonl_lines, now_iso
from .library import DUE_DATE, IndexGateway, with_index
from .staging import clerk_endpoint, scribe_endpoint

registry.REGISTRY.session_hooks = (before_call, after_call, authorize_call)

Purpose = Literal["add_project", "explore", "suggest", "apply", "start_pursuit", "learn",
                  "add_capability", "audited"]
Closure = Literal["authoritative", "partial", "human_judgment"]
PLAN_KEYS = ("project", "question", "map", "ingested", "nothing_found", "no_application", "notes",
            # R13: the separate topics the person asked about, one brief each
            "topics",
            # W1 start_pursuit
            "inventory", "no_dates",
            # W2 learn
            "goal", "deadline", "baseline", "focus", "practice_stopped", "consolidated",
            "scheduled",
            # F2 add_capability
            "candidate", "assessment",
            # HARNESS-03 audited: the Lead's proposed next step - a proposal,
            # never a contract; the Core admits contracts
            "proposal")
UNDERSTANDING_CONFIDENCE = ("shaky", "ok", "solid")
MIN_QUOTE_WORDS = 5
MAX_PROJECT_FILE = 20_000
MAX_PROJECT_LIST = 200


def _store(ctx: Context) -> SessionStore:
    return SessionStore(ctx.vault)


def _project_name(ctx: Context, project: str = "") -> str:
    """The project a project read names: its own `project`, else the open session's.

    With neither, the remedy is naming the project, not opening a research thread (no research
    phase offers read_project). read_project(path=...) with no session
    crashed in the read guard ("'NoneType' object is not iterable"), and the tool's own refusal
    sent the Lead to open_session, where the project could not be read at all."""
    if project:
        return project
    if ctx.session:
        return _store(ctx).load(ctx.session).project
    names = []
    if ctx.vault is not None and (ctx.vault.root / "Projects").is_dir():
        names = sorted(p.stem for p in (ctx.vault.root / "Projects").glob("*.md"))
    known = f" (Projects: {', '.join(names[:12])})" if names else ""
    raise Refusal("SESSION_REQUIRED", "no session is open, so name the project: call it again "
                                      f"with project=<the Project note's name>{known}. Do not "
                                      "open a session to read a project's files.")


def _session(ctx: Context):
    if not ctx.session:
        raise Refusal("SESSION_REQUIRED", "no session is open here: for vault-wide state use tickets/agenda/staging_list/folder_overview (no session needed); open_session or resume_session(id) only to start or continue research work")
    return _store(ctx).load(ctx.session)


def _event(ctx: Context, event: dict[str, Any]) -> None:
    _store(ctx).append(ctx.session, event)


class Waiters:
    """Lets `ask_user` block the turn's own thread until a person answers, the
    same handshake `Broker.check()` already uses for a permission gate
    (broker.py) - a threading.Event per pending question instead of per tool
    call, and an event emitted the moment one starts waiting so the interface
    can show it immediately rather than only once the (now-delayed) tool
    result finally arrives."""

    def __init__(self, timeout: float = 600.0):
        self.timeout = timeout
        self._lock = threading.Lock()
        self._pending: dict[str, threading.Event] = {}
        self._answers: dict[str, str] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._released = False

    def subscribe(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _emit(self, event: dict[str, Any]) -> None:
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:                               # noqa: BLE001
                pass                                        # a broken listener never blocks

    def register(self, key: str) -> threading.Event:
        """Start listening for `key` before its question is recorded, so an
        answer that lands in between still finds it. After `release_all` (a
        Core stop) nothing new waits: the event comes back already set."""
        done = threading.Event()
        with self._lock:
            if self._released:
                done.set()
            else:
                self._pending[key] = done
        return done

    def discard(self, key: str) -> None:
        with self._lock:
            self._pending.pop(key, None)
            self._answers.pop(key, None)

    def wait(self, key: str, done: threading.Event | None = None, **event: Any) -> str | None:
        """Blocks until `answer()` is called with this key, or the timeout
        passes. Returns the answer text, or None if nobody answered in time."""
        if on_writer_thread():
            # It would hold every other write for as long as the person took.
            raise RuntimeError("a question is never waited on inside a vault-writer operation")
        if done is None:
            done = self.register(key)
        self._emit({"type": "question_asked", **event})
        done.wait(self.timeout)
        with self._lock:
            self._pending.pop(key, None)
            answer = self._answers.pop(key, None)
        self._emit({"type": "question_answered", "answered": answer is not None, **event})
        return answer

    def release_all(self) -> int:
        """Stop waiting for every pending question, for good (a Core stop):
        each ask returns as if it timed out, so its thread is parked, and an
        answer arriving afterwards wakes nothing. An answer delivered before
        the stop is kept for the ask it woke (delegate review, GLM-5.3)."""
        with self._lock:
            self._released = True
            pending = list(self._pending.values())
            self._pending.clear()
        for done in pending:
            done.set()
        return len(pending)

    def cancel_session(self, root: Any, session: Any) -> int:
        """Stop waiting for this session's pending questions (a person pressed Stop), without
        closing the Waiters for good. Each ask returns as if it timed out: the turn is freed
        and the question stays in the thread's log for the person to come back to."""
        needle = f"{root}::{session}::"
        with self._lock:
            keys = [k for k in self._pending if k.startswith(needle)]
            done = [self._pending.pop(k) for k in keys]
        for event in done:
            event.set()
        return len(done)

    def answer(self, key: str, text: str) -> bool:
        """True when a call was actually waiting on this key; False when it
        already gave up (timed out), nothing was ever waiting on it, or the
        Core is stopping."""
        with self._lock:
            done = self._pending.get(key)
            if done is None or self._released:
                return False
            self._answers[key] = text
            done.set()
            return True


class PersonWait:
    """A question recorded inside a vault-writer operation, waited on after it.

    Every asking tool returns straight after its question is answered, so the
    wait can move out of the operation without changing what the tool does:
    the registry finishes it once the writer is free (`PERSON_WAIT`).
    """

    def __init__(self, ctx: Context, waiters: Waiters, key: str, done: threading.Event,
                 asked: dict[str, Any], refresh: Callable[[], dict[str, Any]] | None = None):
        self.ctx, self.waiters, self.key, self.done = ctx, waiters, key, done
        self.asked, self.refresh = asked, refresh

    def finish(self, result: dict[str, Any]) -> dict[str, Any]:
        asked = self.asked
        answer_text = self.waiters.wait(self.key, self.done, session=self.ctx.session,
                                        question_id=asked["question_id"],
                                        question=asked["question"], kind=asked["kind"],
                                        options=asked["options"])
        if answer_text is None:
            _event(self.ctx, {"type": "question_expired", "id": asked["question_id"]})
            _event(self.ctx, {"type": "status", "status": "parked",
                              "note": f"question {asked['question_id']} went unanswered"})
            raise Refusal("PERMISSION_UNANSWERED",
                          f"{asked['question_id']} waited {self.waiters.timeout:.0f}s for a "
                          f"person; the session is parked")
        out = {k: v for k, v in result.items() if k not in ("needs_person", "options", "kind")}
        out.update(question_id=asked["question_id"], question=asked["question"],
                   answer=answer_text)
        return {**out, **(self.refresh() if self.refresh is not None else {})}

    def abandon(self) -> None:
        """Nobody will wait here (the writer is still held): the question
        stays open in the thread for the person and the caller to come back to."""
        self.waiters.discard(self.key)


def _waiter_key(ctx: Context, question_id: str) -> str:
    return f"{ctx.vault.root}::{ctx.session}::{question_id}"


def _ask(ctx: Context, question: str, kind: str = "clarify", ref: str = "",
         options: list[str] | None = None,
         refresh: Callable[[], dict[str, Any]] | None = None) -> dict[str, Any]:
    session = _session(ctx)
    qid = f"q{len(session.questions) + 1}"
    waiters: Waiters | None = ctx.extras.get("waiters")
    key = _waiter_key(ctx, qid)
    done = waiters.register(key) if waiters is not None else None
    try:
        _event(ctx, {"type": "question", "id": qid, "question": question, "kind": kind,
                     "ref": ref, "options": options})
    except BaseException:
        if waiters is not None:
            waiters.discard(key)
        raise
    asked = {"needs_person": True, "question_id": qid, "question": question,
             "options": options, "kind": kind}
    if waiters is None:
        # No one able to signal back (e.g. a scripted test with no App
        # behind it): the old, non-blocking shape, unanswered until a
        # caller comes back with `answer` on its own.
        return asked
    wait = PersonWait(ctx, waiters, key, done, asked, refresh)
    if on_writer_thread():
        # Inside a writer operation: the registry waits once it has returned.
        return {**asked, PERSON_WAIT: wait}
    return wait.finish(asked)


# ------------------------------------------------------------------ the thread

@tool("open_session", tier="consult", effect="write", scope="session",
      card=Card("Start a thread: apply (lightweight 3-phase check_in->find->check_out for using "
                "existing library sources, writing notes in Notes/ with write_note/edit_note, "
                "adding tasks with task_add, or Reader work), explore/add_project/suggest "
                "(multi-source research with briefs and offerings), start_pursuit (project/course "
                "setup), or learn (Coach-stance studying with the person)",
                "you need to write notes/tasks in the vault, apply existing sources to a task, or "
                "do multi-search research toward a purpose",
                "Every later result carries the session envelope: phase, open items, "
                "budget left and the next step. For quick summary notes or tasks from papers "
                "already in the library, choose purpose='apply' (not 'learn')"))
def open_session(ctx: Context, purpose: Purpose, project: str = "", question: str = "") -> dict:
    if purpose != "apply" and ctx.tier == "consult":
        raise Refusal("TIER_REFUSED", f"a {purpose} session is Librarian work, granted at "
                                      f"'contribute'; a Reader opens an 'apply' session")
    if project:
        ctx.vault.project_note(project)       # a plain name, or refused: it becomes a path
    # 2026-10-02: a model opened a second thread over the one the person was talking in,
    # which stayed open and empty behind it. The thread being left is parked, and the
    # reply says so, so it can be resumed or closed rather than lie open.
    left = ""
    if ctx.session:
        try:
            previous = _store(ctx).load(ctx.session)
        except Refusal:
            previous = None
        if previous is not None and previous.status == "open":
            _store(ctx).append(previous.id, {"type": "status", "status": "parked",
                                             "note": "left for a new thread"})
            left = previous.id
    session = _store(ctx).new(purpose, project, question)
    ctx.session = session.id
    level = ctx.extras.get("effort")
    if isinstance(level, dict) and level.get("budget_scale", 1.0) != 1.0:
        _store(ctx).append(session.id, {"type": "effort", "level": level["level"],
                                        "budget_scale": level["budget_scale"]})
        session = _store(ctx).load(session.id)
    out = {"opened": session.id, "phases": list(PURPOSES[purpose]),
           **{"session": session.envelope(ctx.vault)},
           **({"parked": f"the thread this conversation had open ({left}) is parked: "
                         f"resume_session({left!r}) to go back to it"} if left else {})}
    if purpose == "learn" and RESEARCH_ASK.search(question) and SOURCES_ASKED.search(question):
        # M0 pass 2: a "find and add sources" request opened as learn, which has no briefs,
        # so its coverage ledger said "no brief" for every topic. Said, not refused: learning
        # how to find sources is a real learn session.
        out["advisory"] = ("this reads as a research request - finding or adding sources: "
                           "`explore` opens a brief per topic and reports what each found, and "
                           "`learn` has no briefs. If that is what was asked, park_session and "
                           "open_session(purpose='explore')")
    elif purpose == "learn" and SUMMARY_OR_NOTE_ASK.search(question) and not STUDY_ASK.search(question):
        out["advisory"] = ("this reads as a request to summarise or write a note/task from library "
                           "sources rather than a coached study session: `apply` "
                           "(check_in -> find -> check_out) unlocks `write_note`, `edit_note`, and "
                           "`task_add` in `find` without Coach stance, and `explore` handles "
                           "multi-source synthesis. If that is what was asked, park_session and "
                           "open_session(purpose='apply', question=...)")
    return out


RESEARCH_ASK = re.compile(r"\b(find|locate|add|collect|gather|curate|search for|look for)\b",
                          re.I)
SOURCES_ASKED = re.compile(r"\b(sources?|resources?|materials?|documentation|papers?|guides?|"
                           r"library)\b", re.I)
SUMMARY_OR_NOTE_ASK = re.compile(r"\b(summari[sz]e|summary|write\s+(?:a\s+)?(?:short\s+)?note|"
                                 r"notes/|draft\s+(?:a\s+)?note|review\s+task|follow-up\s+task)\b",
                                 re.I)
STUDY_ASK = re.compile(r"\b(learn|study|teach\s+me|quiz\s+me|practi[cs]e|coach|understand)\b",
                       re.I)


@tool("list_sessions", tier="consult", effect="read",
      card=Card("Open, parked and closed research threads", "picking a thread back up"))
def list_sessions(ctx: Context, status: str = "") -> dict:
    rows = _store(ctx).list()
    return {"sessions": [r for r in rows if not status or r["status"] == status][:50]}


@tool("resume_session", tier="consult", effect="write", scope="session",
      card=Card("Reopen a parked or closed thread with its plan, briefs and decisions",
                "coming back to earlier work, or discussing what a thread produced"))
def resume_session(ctx: Context, session_id: str) -> dict:
    session = _store(ctx).load(session_id)
    ctx.session = session.id
    if session.status == "parked":
        _event(ctx, {"type": "status", "status": "open"})
    elif session.status == "closed":
        _event(ctx, {"type": "reopened"})
    # REMED-03: what changed while it was parked or closed stales its closures.
    from ..session import reconcile
    reconcile(ctx.vault, session.id)
    return _store(ctx).load(session.id).to_dict(ctx.vault)


@tool("session_status", tier="consult", effect="read",
      card=Card("Where this thread is: phase, plan, briefs, candidates, questions",
                "you have lost track of the walk"))
def session_status(ctx: Context) -> dict:
    return _session(ctx).to_dict(ctx.vault)


@tool("park_session", tier="consult", effect="write", scope="session",
      card=Card("Pause this thread so it can be resumed later", "stopping for now"))
def park_session(ctx: Context, note: str = "") -> dict:
    _event(ctx, {"type": "status", "status": "parked", "note": note})
    return {"parked": ctx.session}


@tool("rewind_session", tier="curate", effect="write", scope="session",
      card=Card("Discard a message and everything after it, in this thread",
                "a message (or its reply) turned out wrong and the thread should continue from "
                "before it - never the model's own call, only the person's"))
def rewind_session(ctx: Context, to_index: int) -> dict:
    store = _store(ctx)
    session = store.load(ctx.session)
    if not 0 <= to_index < len(session.messages):
        raise TypeError(f"no message at index {to_index}; this thread has "
                        f"{len(session.messages)}")
    if to_index < session.min_rewind_index:
        raise Refusal("REWIND_BLOCKED",
                      f"a vault write happened after message {session.min_rewind_index - 1}; "
                      f"rewinding to {to_index} would silently discard it")
    store.truncate_to(ctx.session, to_index)
    fresh = store.load(ctx.session).to_dict(ctx.vault)
    return {"rewound_to": to_index, "messages": fresh["messages"],
            "min_rewind_index": fresh["min_rewind_index"]}


@tool("branch_session", tier="curate", effect="write", scope="session",
      card=Card("Fork a new thread from a message here, leaving this one as it is",
                "exploring a different reply to the same point without losing this thread - "
                "never the model's own call, only the person's"))
def branch_session(ctx: Context, to_index: int) -> dict:
    store = _store(ctx)
    session = store.load(ctx.session)
    if not 0 <= to_index < len(session.messages):
        raise TypeError(f"no message at index {to_index}; this thread has "
                        f"{len(session.messages)}")
    new_id = store.copy_through(ctx.session, to_index)
    return {"branched": new_id}


@tool("update_plan", tier="consult", effect="write", scope="session",
      card=Card("Record the thread's framing and progress: project, question, map, "
                "ingested, nothing_found, no_application, notes",
                "a phase asks you to record something"))
def update_plan(ctx: Context, fields: dict) -> dict:
    unknown = sorted(set(fields) - set(PLAN_KEYS))
    if unknown:
        raise TypeError(f"unknown plan field(s) {unknown}; plan fields are {list(PLAN_KEYS)}")
    if "focus" in fields:
        focus = fields["focus"]
        focus = [f for f in (focus.split(",") if isinstance(focus, str) else focus or [])]
        fields = {**fields, "focus": [str(f).strip() for f in focus if str(f).strip()]}
        if not fields["focus"]:
            raise TypeError("focus is a list of one or more concept names")
    if fields.get("project") and not ctx.vault.project_note(fields["project"]).exists():
        from ..phases import DECLARATION
        purpose = ""
        if ctx.session:
            try:
                purpose = _session(ctx).purpose
            except Exception:  # noqa: BLE001
                purpose = ""
        if purpose and purpose not in DECLARATION.bootstrap_purposes:
            raise TypeError(
                f"no Project note named {fields['project']!r}; an {purpose!r} session does not "
                "require a Project — omit 'project' and record 'question' or 'notes' with "
                "update_plan instead, or name an existing Project"
            )
        raise TypeError(f"no Project note named {fields['project']!r}: create_project first")
    _event(ctx, {"type": "plan", "fields": fields})
    return {"recorded": sorted(fields)}


@tool("record_assumptions", tier="consult", effect="write", scope="session",
      card=Card("Say what you are assuming before you commit, and how each assumption was "
                "settled",
                "the envelope asks for it: before an answer, a proposal or a plan",
                "Checked, not believed: `settled_by` must be a tool this session called "
                "successfully (with `how` - what its result showed), the id of a question the "
                "person answered, or 'unverifiable'. An empty list says you assume nothing"))
def record_assumptions(ctx: Context, assumptions: list[dict]) -> dict:
    """An assumption the model cannot settle is still worth
    recording as `unverifiable`: it is then visible in the session, and belongs
    in the answer's own caveats, instead of being silently relied on."""
    from ..session import HARNESS
    session = _session(ctx)
    items: list[dict[str, str]] = []
    if assumptions:
        problems = []
        answered = {q["id"] for q in session.questions if q.get("answer") is not None}
        for i, raw in enumerate(assumptions or [], 1):
            raw = raw if isinstance(raw, dict) else {"assumption": str(raw)}
            text = str(raw.get("assumption") or "").strip()
            by = str(raw.get("settled_by") or "").strip()
            how = str(raw.get("how") or "").strip()
            by = by.split(":", 1)[1] if by.startswith("ask_user:") else by
            by = _settled_by(by, session, answered, HARNESS)
            if not text:
                problems.append(f"#{i}: no assumption stated")
            elif by == "unverifiable" or by in answered:
                pass
            elif by in HARNESS or not session.called.get(by):
                problems.append(f"#{i} ({text[:40]}): {by or 'nothing'!r} is not a tool this "
                                f"session called successfully, an answered question, or "
                                f"'unverifiable'")
            elif not how:
                problems.append(f"#{i} ({text[:40]}): say what {by}'s result showed (`how`)")
            items.append({"assumption": text, "settled_by": by, "how": how})
        if problems:
            raise TypeError("not recorded: " + "; ".join(problems))
    _event(ctx, {"type": "assumptions", "phase": session.phase,
                 "visit": session.visits.get(session.phase, 1), "items": items})
    return {"recorded": len(items),
            "unverifiable": [a["assumption"] for a in items if a["settled_by"] == "unverifiable"]}


PERSON_WORDS = ("user", "person", "answer", "asked", "ask_user", "told", "confirmed")


def _settled_by(by: str, session, answered: set[str], harness) -> str:
    """What `settled_by` names, read the way models write it (R2):
    - "unverifiable" in any case;
    - a question id (`q2`, `Q2`);
    - "user_answer" / "the person confirmed", meaning the latest answered question;
    - "web_search tool calls", meaning the one called tool it names.
    Anything else is returned as given, for the check to refuse with the valid forms."""
    raw = by.strip()
    key = raw.casefold()
    if key == "unverifiable":
        return "unverifiable"
    ids = {q.casefold(): q for q in answered}
    if key in ids:
        return ids[key]
    tools = [t for t in session.called if t not in harness and t in key]
    if len(tools) == 1:
        return tools[0]
    if any(w in key for w in PERSON_WORDS) and answered:
        order = [q["id"] for q in session.questions if q["id"] in answered]
        return order[-1]
    return raw


@tool("ask_user", tier="consult", effect="write", scope="session",
      card=Card("Ask the person something only they can answer",
                "a phase needs a decision, a fixed constraint, or a disqualifier you do not "
                "know", "The question blocks advancing until it is answered"))
def ask_user(ctx: Context, question: str, options: list[str] | None = None) -> dict:
    # A question the person already answered in this thread is not asked again
    # (2026-10-03: the same question, asked six times): their answer comes back at once.
    session = _session(ctx)
    wanted = _question_key(question)
    earlier = next((q for q in reversed(session.questions) if q.get("answer") is not None
                    and _question_key(q["question"]) == wanted), None)
    if earlier is not None:
        return {"question_id": earlier["id"], "question": question,
                "answer": earlier["answer"], "answered_earlier": True}
    return _ask(ctx, question, "clarify", "", options)


def _question_key(text: str) -> str:
    """A question as asked, without its asides ("(BRIEF_REQUIRED)", "(this is q1)")."""
    text = re.sub(r"\([^)]*\)", " ", str(text or "").lower())
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text).split())


def _thread_disqualifiers(session) -> list[str]:
    """What the person has said a candidate must not assume, in this thread."""
    out: list[str] = []
    for q in session.questions:
        if q.get("kind") == "disqualifier" or "must a candidate not assume" in q["question"]:
            answer = str(q.get("answer") or "").strip()
            if answer and answer.lower() not in ("none", "no", "n/a") and answer not in out:
                out.append(answer)
    for brief in session.briefs.values():
        for d in brief.disqualifiers:
            if d and d not in out:
                out.append(d)
    return out


def _thread_said_none(session) -> bool:
    """The person already answered the disqualifier question in this thread, with nothing to rule out."""
    return any((q.get("kind") == "disqualifier" or "must a candidate not assume" in q["question"])
               and str(q.get("answer") or "").strip() for q in session.questions)


@tool("answer", tier="curate", effect="write", scope="session",
      card=Card("Record the person's answer to a question the session asked",
                "the person has answered",
                "A person's answer: surfaces route this to the person, never to the model. "
                "Wakes the call still waiting on it, if one still is"))
def answer(ctx: Context, question_id: str, answer: str) -> dict:
    session = _session(ctx)
    if not any(q["id"] == question_id for q in session.questions):
        raise TypeError(f"no question {question_id!r} in this session")
    if (ctx.extras.get("actor") or {}).get("kind") == "agent":
        raise Refusal("PERSON_CONFIRMS", "the reserved answer must come from the person")
    _event(ctx, {"type": "answer", "id": question_id, "answer": answer, "by": ctx.tier})
    asked = next(q for q in session.questions if q["id"] == question_id)
    if asked["kind"] == "budget" and str(answer).strip().lower().startswith(("extend", "yes")):
        # The person granted it: their answer is the extension (request_budget)
        found = re.search(r"[0-9]+", str((asked.get("options") or [""])[0]))
        add = int(found.group()) if found else 10
        _event(ctx, {"type": "budget", "phase": asked.get("ref") or session.phase,
                     "add": max(1, min(add, 50)), "reason": "granted by the person",
                     "by": ctx.tier})
    waiters: Waiters | None = ctx.extras.get("waiters")
    resumed = bool(waiters and waiters.answer(_waiter_key(ctx, question_id), answer))
    return {"answered": question_id, "resumed": resumed}


@tool("advance", tier="consult", effect="write", scope="session",
      resolve={"target": "phase"},
      card=Card("Move the thread to its next phase, or back to an earlier one",
                "the envelope says the phase is complete, or a phase needs redoing",
                "Refused with what is missing when the exit condition is not met"))
def advance(ctx: Context, target: str = "", reason: str = "") -> dict:
    session = _session(ctx)
    phases = session.phases
    here = phases.index(session.phase)
    if target:
        if target not in phases:
            raise TypeError(f"{target!r} is not a phase of {session.purpose}: {list(phases)}")
        if target == session.phase:
            return {"moved": False, "phase": target, "missing": session.missing(ctx.vault)}
        if phases.index(target) < here:
            _event(ctx, {"type": "phase", "to": target, "back": True, "reason": reason})
            return {"moved": target, "back": True}
    missing = session.missing(ctx.vault)
    if missing:
        return {"moved": False, "missing": missing}
    if here + 1 >= len(phases) and session.purpose == "audited":
        # HARNESS-03: reduce leads to the next round, with fresh phase budgets.
        limit = session.audited_round_limit(ctx.vault)
        if session.audit_round >= limit:
            return {"moved": False,
                    "missing": [f"round limit reached ({limit}): close_session naming what is "
                                "unresolved, or the person raises [session] audited_max_rounds"]}
        _event(ctx, {"type": "phase", "to": phases[0], "round": True, "reason": reason})
        return {"moved": phases[0], "round": session.audit_round + 1}
    if here + 1 >= len(phases):
        return {"moved": False, "missing": ["this is the last phase: close_session"]}
    to = phases[here + 1]
    skipped = ""
    if to == "search" and session.briefs and all(b.verdict == "covered"
                                                 for b in session.briefs.values()):
        to, skipped = "judge", "search: every brief's coverage verdict is already 'covered'"
    if target and target != to and phases.index(target) > phases.index(to):
        raise TypeError(f"phases are walked in order; the next phase is {to!r}")
    _event(ctx, {"type": "phase", "to": to, "skipped": skipped})
    seeded = []
    if skipped:
        # A skipped search must not leave Judge with nothing to judge: what each brief's
        # own search already holds becomes its candidates (2026-11-18: a covered brief
        # ended in `record_synthesis(outcome='nothing')` for an agent following `next`).
        for brief in session.briefs.values():
            for name in brief.held:
                if name not in session.candidates and name not in seeded:
                    _event(ctx, {"type": "candidate", "source": name, "brief": brief.id,
                                 "via": "brief_held"})
                    seeded.append(name)
    return {"moved": to, **({"skipped": skipped} if skipped else {}),
            **({"candidates_from_briefs": seeded} if seeded else {})}


@tool("close_session", tier="consult", effect="write", phases=("check_out", "next", "reduce"),
      card=Card("Close the thread with its summary and what the library failed to answer",
                "check out: briefs closed, work recorded",
                "A session with a project also writes the summary to that project's own "
                "Current Focus, so the pursuit's note reflects where it stands without a "
                "separate write"))
def close_session(ctx: Context, summary: str, gaps: str) -> dict:
    session = _session(ctx)
    missing = session.missing(ctx.vault)
    if missing:
        return {"closed": False, "missing": missing}
    if not summary.strip() or not gaps.strip():
        raise TypeError("a session closes with a summary and the gaps (write 'none' if the "
                        "library answered everything)")
    done = session.completion()
    if done["gaps"] and gaps.strip().lower() in ("none", "no gaps", "n/a", "-"):
        raise TypeError(f"the briefs say otherwise - name these gaps: {'; '.join(done['gaps'])}")
    _event(ctx, {"type": "closed", "summary": summary, "gaps": gaps})
    if session.project:
        path = ctx.vault.project_note(session.project)
        if path.is_file():
            IndexGateway(ctx).run(lambda engine: None)
            loaded = notes.load(path)
            body = notes.with_section(loaded.body, "Current Focus", summary.strip())
            atomic_write_text(path, notes.render(loaded.frontmatter, body))
            with_index(ctx, lambda index: index.upsert(path))
    return {"closed": session.id, "completion": done}


@tool("set_requirement", tier="curate", effect="write", scope="session",
      card=Card("Set or revise a requirement of an audited session",
                "the person states what the audited work must achieve, or changes it",
                "The person's own decision: a model proposes, it never sets one. A revision "
                "reopens the requirement and makes earlier results and closures stale. "
                "verifiers optionally names, per predicate, the verifier a contract must plan "
                "for it"))
def set_requirement(ctx: Context, requirement_id: str, text: str,
                    closure: Closure = "authoritative", predicates: list[str] | None = None,
                    verifiers: dict | None = None) -> dict:
    session = _session(ctx)
    if session.purpose != "audited":
        raise TypeError("requirements belong to an audited session: "
                        "open_session(purpose='audited')")
    existing = session.audit.requirements.get(requirement_id)
    revision = existing["revision"] + 1 if existing else 1
    # `by` comes from who is calling (this tool is the person's tier alone),
    # never from an argument a model could fill in.
    _store(ctx).append_audit(session.id, {
        "type": "requirement", "id": requirement_id, "revision": revision, "text": text,
        "closure": closure, "predicates": list(predicates or []),
        "verifiers": dict(verifiers or {}), "by": "person"})
    return {"requirement": requirement_id, "revision": revision,
            "session": _store(ctx).load(session.id).envelope(ctx.vault)}


@tool("audit_projection", tier="consult", effect="read",
      card=Card("The bounded view of this audited session the Manager plans from",
                "deciding the next step in an audited session",
                "Active requirements in full with each predicate's outcome, the current "
                "contract, open questions, budget and what the Core can admit; older reports "
                "by id only. fits=False means the requirements must be split or narrowed"))
def audit_projection(ctx: Context, token_budget: int = 6000) -> dict:
    from ..audit_projection import capability_manifest, project
    from ..agent_runtime import AgentProfile
    from ..loop import _projects_on
    session = _session(ctx)
    if session.purpose != "audited":
        raise TypeError("only an audited session has a Manager projection")
    selected = str(ctx.extras.get("agent_profile") or "")
    store = ctx.extras.get("profile_store")
    profile = None
    context_errors: list[str] = []
    if selected:
        try:
            if store is None:
                raise KeyError("selected profile store is unavailable")
            profile = store.get(selected)
        except (KeyError, TypeError, ValueError) as exc:
            # Never let a missing/corrupt selected profile broaden a model's
            # projection. The read fallback is informational only; dispatch
            # still fails at App._active_agent_profile.
            profile = AgentProfile("unavailable", "lead", allowed_bundles=["read"],
                                   permission_ceiling="consult",
                                   required_qualification="experimental")
            context_errors.append(str(exc))
    snapshot: dict[str, Any] = {}
    derive = ctx.extras.get("capability_context")
    if callable(derive):
        try:
            found = derive(selected)
            if not isinstance(found, dict):
                raise TypeError("effective dispatch context did not return an object")
            snapshot = found
        except Exception as exc:  # noqa: BLE001 - fail-closed informational projection
            context_errors.append(f"effective dispatch context unavailable: {exc}")
            snapshot = {"roots": [], "routes": {
                role: {"available": False,
                       "reason": "effective dispatch context unavailable"}
                for role in ("lead", "scribe", "clerk", "research_helper")}}
    if snapshot.get("profile_error"):
        context_errors.append(str(snapshot["profile_error"]))
    if snapshot.get("root_error"):
        context_errors.append(str(snapshot["root_error"]))
    manifest = capability_manifest(
        tier=ctx.tier, profile=profile,
        roots=snapshot.get("roots") if "roots" in snapshot else None,
        routes=snapshot.get("routes") if isinstance(snapshot.get("routes"), dict) else None,
        projects_on=_projects_on(ctx.vault))
    if context_errors:
        manifest["context_errors"] = list(dict.fromkeys(context_errors))
    view = project(session, _store(ctx).events(session.id), manifest=manifest,
                   vault=ctx.vault, token_budget=max(500, min(int(token_budget), 50_000)))
    # HARNESS-06: the Manager was invoked on exactly this view; keep its digest
    # and the post-filter bundle count with the session.
    _event(ctx, {"type": "manager_view", "digest": view["digest"],
                 "round": session.audit_round, "fits": view["fits"],
                 "bundles": manifest["bundle_counts"]})
    # Where this session's drafts go: a contract that stages names it as a write
    # target before admission, so the Manager must know it first (G5 readiness).
    from .audited import staging_folder
    return {**view, "staged_in": staging_folder(ctx, session.id)}


# Tier consult, like ask_user, park_session and advance (W1, 2026-11-20): it only asks the person,
# whose "Extend" adds the calls, and a spent budget tells every reader to use it - an apply
# session, at consult, was told to request_budget and could never be offered it.
@tool("request_budget", tier="consult", effect="write", scope="session",
      card=Card("Ask the person for more calls for this phase, with a one-click answer",
                "the phase's budget is spent with its work unfinished",
                "The person's 'Extend' answer adds the calls; 'Not now' leaves the phase as it "
                "is. Never ask with ask_user for this: only this question extends anything"))
def request_budget(ctx: Context, reason: str, add: int = 10) -> dict:
    session = _session(ctx)
    add = max(1, min(int(add), 50))
    # What is left once the person has answered: their "Extend" adds to it.
    left = lambda: {"budget_left": _session(ctx).budget_left()}
    out = _ask(ctx, f"The {session.phase} budget is spent. {reason.strip()} Extend it by "
                    f"{add} calls?", "budget", session.phase, [f"Extend by {add} calls", "Not now"],
               refresh=left)
    return {**left(), **out}


@tool("extend_budget", tier="curate", effect="write", scope="session",
      returns=("phase", "added", "budget_left"),
      card=Card("Give the current phase more calls", "a person sees the phase's budget spent "
                "with its work unfinished", "A person's action only: the model asks, it "
                "does not extend its own budget"))
def extend_budget(ctx: Context, add: int = 10, reason: str = "") -> dict:
    session = _session(ctx)
    add = max(1, min(int(add), 50))
    _event(ctx, {"type": "budget", "phase": session.phase, "add": add, "reason": reason})
    return {"phase": session.phase, "added": add,
            "budget_left": _session(ctx).budget_left()}


# ------------------------------------------------------------------- framing

def _axis_value(model, shape: str, field_name: str, value: str) -> str:
    """The permitted value `value` names: exact, or the one permitted value it matches
    ignoring case, or the one it is a prefix of (`learn` -> `learning`). Never a guess
    between two."""
    permitted = model.axes_for(shape).get(field_name)
    if not permitted or value in permitted:
        return value
    key = value.strip().casefold()
    same = [p for p in permitted if p.casefold() == key]
    prefixed = [p for p in permitted if key and p.casefold().startswith(key)]
    for found in (same, prefixed):
        if len(found) == 1:
            return found[0]
    raise TypeError(f"{field_name}={value!r} is not one of {permitted}")


@tool("create_project", tier="contribute", effect="vault_write", phases=("frame", "goal", "check_in"),
      card=Card("Create the Project note a thread works toward - a pursuit (course, job, "
                "project, research or learning) with its own goal, milestones and focus",
                "framing a new project",
                "Fixed constraints are axis values; standing disqualifiers apply to every brief"))
def create_project(ctx: Context, name: str, stage: str, summary: str,
                   constraints: dict | None = None, disqualifiers: list[str] | None = None,
                   aliases: list[str] | None = None, repository: str = "",
                   pursuit_kind: str = "project", started: str = "", horizon: str = "",
                   goal: str = "") -> dict:
    safe = notes.safe_name(name)
    if not safe:
        raise TypeError("a project needs a name")
    pursuit_kind, stage, bounds = IndexGateway(ctx).run(lambda engine: (
        _axis_value(engine.index.model, "project", "pursuit_kind", pursuit_kind),
        _axis_value(engine.index.model, "project", "stage", stage),
        Constraints.of(constraints, engine.permitted_axes("source")).values))
    path = ctx.vault.root / "Projects" / f"{safe}.md"
    if path.exists():
        _event(ctx, {"type": "plan", "fields": {"project": safe}})
        return {"exists": True, "project": safe, "path": f"Projects/{safe}.md"}
    fm: dict[str, Any] = {"type": "project", "status": "active", "stage": stage,
                          "pursuit_kind": pursuit_kind, "session": ctx.session or ""}
    if aliases:
        fm["aliases"] = aliases
    if bounds:
        fm["constraints"] = {a: list(v) for a, v in bounds.items()}
    if disqualifiers:
        fm["disqualifiers"] = disqualifiers
    if repository:
        fm["repository"] = repository
    if started:
        fm["started"] = started
    if horizon:
        fm["horizon"] = horizon
    body = notes.compose(safe, [
        ("Summary", summary),
        ("Goal", goal.strip() or "Not yet stated."),
        ("Milestones", "None yet."),
        ("Current Focus", "Not yet started."),
        ("Fixed Constraints", "\n".join(f"- {a}: {', '.join(v)}" for a, v in
                                        bounds.items()) or "None stated."),
        ("Standing Disqualifiers", "\n".join(f"- {d}" for d in disqualifiers or []) or
         "None stated."),
        ("Open Needs", "Recorded as briefs in the sessions that work on this project."),
        ("Decisions", "None recorded."),
        ("Reflections", "None yet.")])
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, notes.render(fm, body))
    with_index(ctx, lambda index: index.upsert(path))
    if ctx.session:
        _event(ctx, {"type": "plan", "fields": {"project": safe}})
        _event(ctx, {"type": "write", "tool": "create_project", "path": f"Projects/{safe}.md"})
    return {"created": f"Projects/{safe}.md", "project": safe}


@tool("read_project", tier="consult", effect="read", needs_projects=True,
      card=Card("Read the project's own files, read-only",
                "mapping a project for a suggestion (1A)",
                "Lists the project's repository, or returns one file's text. A long file "
                "comes in parts: read again with offset=next_offset for the rest. Only a "
                "folder a person allowed in Settings -> Projects; every read is logged in its "
                "librarian-app/. Never writes to a project: changing a file is "
                "project_edit, allowed separately (OBSERVER_WITHOUT_ACTUATION)"))
def read_project(ctx: Context, path: str = "", project: str = "", offset: int = 0) -> dict:
    from ..credentials import refuse_credentials, credential_path
    refuse_credentials(path)
    # `project` names a folder a person allowed, so a caller with no session (a helper agent, or a
    # session opened for something else) can read it; without it, the session's own project is read.
    session = _session(ctx) if (ctx.session and not project) else None
    root = _project_root(ctx, _project_name(ctx, project))
    from .. import projects
    projects.log(root, {"event": "read", "path": path or "(listing)",
                        "session": session.id if session else (ctx.session or "")}, vault=ctx.vault)
    if not path:
        # structure._files walks with os.walk and prunes .git, .venv, node_modules, build output and
        # the sidecar before descending (a rglob over a real checkout took minutes: F-04), and drops
        # credential and generated paths. The listing also hides dotfiles, as it always has.
        from .. import structure
        files = [f for f in structure._files(root)
                 if not any(part.startswith(".") for part in f.split("/"))]
        if ctx.session:
            _event(ctx, {"type": "plan", "fields": {"project_read": f"listed {len(files)} files"}})
        return {"root": str(root), "files": files[:MAX_PROJECT_LIST], "total": len(files)}
    target = (root / path).resolve()
    refuse_credentials(target)
    # Version-control and library state is never a project file an agent needs, and a remote URL in
    # .git/config can carry a password (F-03). Other dotfiles (.github, .gitignore) stay readable.
    from .browse import STRUCTURAL_DOT_DIRS
    if target != root and root in target.parents and any(
            part in STRUCTURAL_DOT_DIRS or part == "librarian-app"
            for part in target.relative_to(root).parts):
        raise TypeError(f"{path!r}: version-control and library state is not readable here")
    if root not in target.parents or not target.is_file():
        raise TypeError(f"{path!r} is not a file inside the project")
    before_stat = target.stat()
    revision_before = projects.revision(root)
    raw = target.read_bytes()
    after_stat = target.stat()
    if (before_stat.st_mtime_ns, before_stat.st_size) != (after_stat.st_mtime_ns, after_stat.st_size):
        raise TypeError(f"{path!r} changed while it was being read; read it again")
    revision_after = projects.revision(root)
    if revision_before != revision_after:
        raise TypeError(f"{path!r} changed revision while it was being read; read it again")
    text = raw.decode("utf-8", errors="replace")
    relative = target.relative_to(root).as_posix()
    # A file longer than one part is paged, never silently cut (contract 4).
    from ..work_context import page_fields
    part = page_fields(text, offset, MAX_PROJECT_FILE, what=repr(path), remedy_tool="read_project")
    if ctx.session:
        shown = path if "omission" not in part else \
            f"{path} (characters {part['offset']}-{part['offset'] + len(part['text'])} of {len(text)})"
        _event(ctx, {"type": "plan", "fields": {"project_read": shown}})
    out = {"path": path, **part,
           "cite_as": f"project:{path}", "revision": revision_after,
           "sha256": hashlib.sha256(raw).hexdigest(),
           "dirty": projects.file_dirty(root, relative)}
    if ctx.session:
        import os
        _event(ctx, {"type": "project_read_snapshot", "project": _project_name(ctx, project),
                     "path": relative, "root_sha256": hashlib.sha256(
                         os.path.normcase(str(root.resolve())).encode("utf8")).hexdigest(),
                     "revision": revision_after, "sha256": out["sha256"],
                     "scope": "file snapshot before downstream result clipping"})
    return out


DEFER_PROJECT_PAGE: ContextVar[bool] = ContextVar("defer_project_page", default=False)


def record_project_page(ctx: Context, arguments: dict, result: dict) -> None:
    """Record the precise page returned to a caller, without copying source text."""
    if not ctx.session or "error" in result or not isinstance(result.get("text"), str):
        return
    page = result["text"]
    offset = result.get("offset")
    if not page or type(offset) is not int or offset < 0 or not result.get("sha256"):
        return
    import os
    project = _project_name(ctx, str(arguments.get("project") or ""))
    root = _project_root(ctx, project)
    target = (root / str(arguments.get("path") or "")).resolve()
    if root not in target.parents:
        return
    _event(ctx, {"type": "project_page_returned", "project": project,
                 "path": target.relative_to(root).as_posix(),
                 "root_sha256": hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf8")).hexdigest(),
                 "revision": result.get("revision"), "sha256": result["sha256"],
                 "offset": offset, "length": len(page),
                 "page_sha256": hashlib.sha256(page.encode("utf8")).hexdigest(),
                 "scope": "page returned to caller; model consumption not established"})


@tool("verify_project_evidence", tier="consult", effect="read", needs_projects=True,
      card=Card("Recheck a saved project evidence locator against the current source",
                "another session needs to verify the project page cited by an offering",
                "Pass the offering claim's project_evidence and project-relative path. This reads "
                "under current project permission and reports matched, changed or incomplete; "
                "use read_project separately to inspect the source text."))
def verify_project_evidence(ctx: Context, project: str, path: str, expected: dict) -> dict:
    """Compare a bounded saved page with a fresh, independently authorized read."""
    import os
    if not isinstance(expected, dict):
        raise TypeError("expected must be project_evidence from an offering claim")
    offset, length = expected.get("offset"), expected.get("length")
    if type(offset) is not int or offset < 0 or type(length) is not int or not 0 < length <= MAX_PROJECT_FILE:
        raise TypeError("project evidence needs a nonnegative offset and a page length of 1..20000")
    for key in ("sha256", "root_sha256", "page_sha256"):
        if not isinstance(expected.get(key), str) or not re.fullmatch(r"[0-9a-f]{64}", expected[key]):
            raise TypeError(f"project evidence needs a valid {key}")
    if not isinstance(expected.get("revision"), str) or not expected["revision"]:
        raise TypeError("project evidence needs a revision")
    quote = expected.get("quote", "")
    if not isinstance(quote, str) or len(quote) > 4000:
        raise TypeError("project evidence quote must be text of at most 4000 characters")
    # The nested read passes the ordinary registry, access and project-root checks.
    # It returns no source text to this tool's caller, so do not record its page as delivered.
    token = DEFER_PROJECT_PAGE.set(True)
    try:
        read = REGISTRY.call("read_project", {"project": project, "path": path, "offset": offset}, ctx)
    finally:
        DEFER_PROJECT_PAGE.reset(token)
    if "error" in read:
        return read
    root = _project_root(ctx, _project_name(ctx, project))
    root_sha256 = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf8")).hexdigest()
    if root_sha256 != expected["root_sha256"] or read.get("revision") != expected["revision"] or read.get("sha256") != expected["sha256"]:
        return {"status": "changed", "detail": "Project root, revision or file bytes no longer match the saved evidence."}
    text = read.get("text")
    if not isinstance(text, str) or len(text) < length:
        return {"status": "incomplete", "detail": "The current read allocation cannot cover the saved page; use a larger allocation."}
    page = text[:length]
    if (hashlib.sha256(page.encode("utf8")).hexdigest() != expected["page_sha256"]
            or (quote and _normal(quote) not in _normal(page))):
        return {"status": "changed", "detail": "The saved page or quotation no longer matches."}
    return {"status": "matched", "project": project, "path": path,
            "revision": read["revision"], "sha256": read["sha256"],
            "offset": offset, "length": length, "page_sha256": expected["page_sha256"],
            "next": "Use read_project under your current access to inspect the source text."}


# --------------------------------------------------------------- W2 · learn

@tool("understanding_record", tier="contribute", effect="vault_write", phases=("baseline", "practice", "consolidate"),
      resolve={"concept": "note"},
      returns=("concept", "recorded"),
      card=Card("Record what the person understands about a concept, in their own words",
                "a learn session's practice or consolidate phase",
                "own_words is the person's own explanation, never the model's paraphrase of "
                "it - appended, dated, to the concept's own Understanding section"))
def understanding_record(ctx: Context, concept: str, own_words: str,
                         confidence: Literal["shaky", "ok", "solid"]) -> dict:
    if not own_words.strip():
        raise TypeError("own_words needs the person's own explanation, not a summary of it")
    row = IndexGateway(ctx).run(lambda engine: engine.index.note_row(concept))
    if row is None or row["shape"] != "concept":
        raise TypeError(f"no concept named {concept!r}; names are exact")
    path = ctx.vault.root / row["path"]
    loaded = notes.load(path)
    # The person's local date - the same calendar `agenda` buckets review tasks by.
    entry = (f"- {date.today().isoformat()} (confidence: {confidence}): "
             f"{notes.one_line(own_words, 'own_words')}")
    body = notes.append_to_section(loaded.body, "Understanding", entry)
    atomic_write_text(path, notes.render(loaded.frontmatter, body))
    with_index(ctx, lambda index: index.upsert(path))
    if ctx.session:
        _event(ctx, {"type": "write", "tool": "understanding_record", "concept": row["name"],
                     "path": row["path"]})
    return {"concept": row["name"], "recorded": entry}


UNDERSTANDING_REVIEW = re.compile(r"^Review: (.+)$")


@tool("understanding_due", tier="consult", effect="read",
      returns=("due",),
      card=Card("Concepts with a review task that is due today or overdue",
                "starting a learn session's spaced review, if the Spaced Repetition plugin "
                "is not installed",
                "Reads the review tasks `task_add(heading='Understanding')` writes on a "
                "concept's own note - the same checkboxes agenda() already scans"))
def understanding_due(ctx: Context) -> dict:
    return {"due": _due_reviews(ctx)}


def _due_reviews(ctx: Context) -> list[dict[str, str]]:
    buckets = _agenda.scan(ctx.vault)
    due = []
    for bucket in ("overdue", "today"):
        for entry in buckets[bucket]:
            match = UNDERSTANDING_REVIEW.match(entry["text"])
            if match:
                due.append({"concept": match.group(1).strip(), "note": entry["note"],
                           "due": entry["due"]})
    return due


@tool("review_due_open", tier="contribute", effect="write", scope="session",
      returns=("opened", "already_waiting"),
      card=Card("Open a parked learn session for each concept whose review is due",
                "review tasks have piled up and the Spaced Repetition plugin is not installed",
                "Each opens framed for a review (goal, baseline and focus filled), parked for "
                "the person to resume from Sessions; a concept with a review already open or "
                "parked is skipped, so running it twice opens nothing new"))
def review_due_open(ctx: Context, limit: int = 5) -> dict:
    """W4's auto-open half. A learn session walks goal ->
    baseline -> focus before practice (phases are never skipped), so a review
    is opened with those three already recorded: resuming it, each advances
    at once, and the person's time goes to the practice itself."""
    store = _store(ctx)
    waiting = {row["question"] for row in store.list()
               if row["purpose"] == "learn" and row["status"] in ("open", "parked")}
    opened, skipped, seen = [], [], set()
    for entry in _due_reviews(ctx):
        concept = entry["concept"]
        question = f"Review: {concept}"
        if concept.casefold() in seen:
            continue
        seen.add(concept.casefold())
        if question in waiting:
            skipped.append(concept)
            continue
        if len(opened) >= max(1, limit):
            break
        session = store.new("learn", "", question)
        store.append(session.id, {"type": "plan", "fields": {
            "goal": f"Recall and use {concept} again: its review fell due on {entry['due']}",
            "baseline": "Learned before (see its Understanding section); this is a spaced review",
            "focus": [concept]}})
        store.append(session.id, {"type": "status", "status": "parked",
                                  "note": "opened by review_due_open: resume it to review"})
        opened.append({"session": session.id, "concept": concept, "due": entry["due"],
                       "note": entry["note"]})
    return {"opened": opened, "already_waiting": skipped}


def _no_project_note(ctx: Context, project: str) -> str:
    """Why `project` names no Project note, and what does. r3 2026-12-17: the Lead asked for
    'dev-repo' (the attached folder's name and its graph label) and was told "create_project
    first" beside an attached, scanned Gate2-DevRepo; it then searched for ~15 calls. A folder
    name points at the project attached there; otherwise the known names are listed. Never
    resolved silently: the caller repeats the call with the name it means."""
    from .. import projects
    wanted = str(project or "").strip().casefold()
    roots = projects.state(ctx.vault).get("roots") or []
    for r in roots:
        if r.get("project") and Path(str(r.get("path") or "")).name.casefold() == wanted:
            return (f"{project!r} is the folder of the attached project {r['project']!r}: "
                    f"call again with project={r['project']!r}")
    folder = ctx.vault.root / "Projects"
    notes_named = {p.stem for p in folder.glob("*.md")} if folder.is_dir() else set()
    known = sorted(notes_named | {str(r["project"]) for r in roots if r.get("project")})
    if known:
        return (f"project {project!r} has no Project note; this library's projects are "
                f"{', '.join(repr(k) for k in known[:12])}"
                + (" and more" if len(known) > 12 else "")
                + ": use one of those names, or create_project for a new one")
    return f"project {project!r} has no Project note yet: create_project first"


def _project_root(ctx: Context, project: str) -> Path:
    """The project's folder - only one a person allowed (Settings -> Projects). The Project
    note's `repository:` is honoured when it names such a folder; the model never can."""
    from .. import projects
    if not project:
        raise Refusal("SESSION_REQUIRED", "this session has no project")
    path = ctx.vault.project_note(project)
    if not path.exists():
        raise TypeError(_no_project_note(ctx, project))
    repository = str(notes.load(path).frontmatter.get("repository") or "")
    # The note's own name, not the alias or spelling it was found by (Vault.project_note).
    return projects.root_for(ctx.vault, path.stem, repository)


@tool("project_scan", tier="contribute", effect="write", scope="session", needs_projects=True,
      returns=("project", "revision", "components", "relations", "written"),
      card=Card("Map the project's components and how they relate, into its librarian-app/",
                "starting work on a project, or after it has changed",
                "Reads the project's structure (static: never runs it) and writes only in "
                "its librarian-app/ sidecar - paths, revision and maps, no copies of files"))
def project_scan(ctx: Context, project: str = "") -> dict:
    from .. import projects
    session = SessionStore(ctx.vault).load(ctx.session) if ctx.session else None
    name = project or (session.project if session else "")
    root = _project_root(ctx, name)
    return projects.scan(ctx.vault, root, name)


@tool("project_edit", tier="contribute", effect="write", scope="session", needs_projects=True,
      previews=True, returns=("path", "applied", "diff"),
      card=Card("Change one file in an allowed project folder: replace one exact snippet, or "
                "create a new file - shown as a diff first with dry_run",
                "a proposed change has been agreed and the person allowed edits in that folder",
                "Edits must be allowed per folder (Settings -> Projects), separately from "
                "reading; a person is asked before every applied edit. Never touches "
                "librarian-app/, .git or dot-folders; nothing is run. Each edit is logged in "
                "librarian-app/logs/ with its diff and a backup"))
def project_edit(ctx: Context, path: str, new_text: str,
                 mode: Literal["replace", "create"] = "replace", old_text: str = "",
                 dry_run: bool = False, project: str = "", expected_digest: str = "") -> dict:
    from .. import projects
    if not dry_run and ctx.extras.get("broker") is None and ctx.tier != "curate":
        raise Refusal("PERMISSION_DENIED", "an applied project edit is asked of a person, and "
                                           "this surface has no one to ask: preview it with "
                                           "dry_run=true and apply it from the app")
    session = SessionStore(ctx.vault).load(ctx.session) if ctx.session else None
    name = project or (session.project if session else "")
    root = _project_root(ctx, name)
    out = projects.edit(ctx.vault, root, path, mode, new_text, old_text, dry_run,
                        session.id if session else "", expected_digest)
    if out["applied"] and session:
        _event(ctx, {"type": "write", "tool": "project_edit",
                     "path": f"project:{out['path']}"})
    return out


@tool("project_restore", tier="contribute", effect="write", scope="session", needs_projects=True,
      previews=True, returns=("path", "applied", "diff"),
      card=Card("Undo a project edit: put back the previous text of a file from the backup an "
                "applied project_edit returned - shown as a diff first with dry_run",
                "an edit turned out wrong and should be reverted",
                "Asked before every call, like project_edit, and logged; the text it replaces "
                "is backed up in turn, so a restore can itself be restored"))
def project_restore(ctx: Context, backup: str, dry_run: bool = False, project: str = "") -> dict:
    from .. import projects
    if not dry_run and ctx.extras.get("broker") is None and ctx.tier != "curate":
        raise Refusal("PERMISSION_DENIED", "an applied project restore is asked of a person, and "
                                           "this surface has no one to ask: preview it with "
                                           "dry_run=true and apply it from the app")
    session = SessionStore(ctx.vault).load(ctx.session) if ctx.session else None
    name = project or (session.project if session else "")
    root = _project_root(ctx, name)
    out = projects.restore(ctx.vault, root, backup, dry_run, session.id if session else "")
    if out["applied"] and session:
        _event(ctx, {"type": "write", "tool": "project_restore",
                     "path": f"project:{out['path']}"})
    return out


@tool("project_map", tier="consult", effect="read", needs_projects=True,
      returns=("project", "revision", "components", "relations"),
      card=Card("The project's components and relations from its last scan",
                "working in a project: which module does what, and what depends on what",
                "Follow the separate component and relation offsets with the returned snapshot to read every page."))
def project_map(ctx: Context, project: str = "", kind: str = "", limit: int = 60,
                component_offset: int = 0, relation_offset: int = 0, snapshot: str = "",
                root_sha256: str = "") -> dict:
    import json as _json
    import os
    name = _project_name(ctx, project)
    root = _project_root(ctx, name)
    root_identity = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf8")).hexdigest()
    if root_sha256 and root_sha256 != root_identity:
        raise TypeError("the project root changed; select and scan it again")
    from .. import projects
    app = projects.sidecar(ctx.vault, root)
    components = app / "data" / "components.json"
    if not components.is_file():
        raise TypeError(f"{name!r} has not been scanned yet: project_scan")
    raw_components = components.read_bytes()
    raw_relations = (app / "information" / "map.json").read_bytes()
    data = _json.loads(raw_components)
    info = _json.loads(raw_relations)
    identity = hashlib.sha256(raw_components + b"\0" + raw_relations).hexdigest()
    if snapshot and snapshot != identity:
        raise TypeError("the project map changed; restart pagination from offset zero")
    if (data["revision"] != info["revision"] or data.get("coverage") != info.get("coverage")
            or data.get("scan_id") != info.get("scan_id")):
        raise TypeError("the project map contains different scan generations; scan again")
    if min(component_offset, relation_offset) < 0:
        raise TypeError("project map offsets must be non-negative")
    freshness = projects.map_source_freshness(root, data)
    if freshness["state"] == "stale":
        raise TypeError("the project map is stale; scan again: " + freshness["reason"])
    rows = [d for d in data["data"] if not kind or d["kind"] == kind]
    relations = info["information"]
    component_end = min(len(rows), component_offset + limit)
    relation_end = min(len(relations), relation_offset + limit)
    return {"project": name, "revision": data["revision"], "scanned_at": data["scanned_at"],
            "root_sha256": root_identity, "snapshot": identity, "coverage": data.get("coverage"), "source_freshness": freshness,
            "components": rows[component_offset:component_end],
            "relations": relations[relation_offset:relation_end], "total": len(rows),
            "relations_total": len(relations),
            "next_component_offset": component_end if component_end < len(rows) else None,
            "next_relation_offset": relation_end if relation_end < len(relations) else None}


_PROJECT_RUNGS = ("component_purpose", "impact_and_counterfactual", "application_synthesis_patterns")
_CLAIM_KINDS = ("observation", "interpretation", "counterfactual")


def _validate_upstream_rungs(ctx: Context, upstream_rungs: list[str] | None, *,
                             required_rungs: tuple[str, ...] = ()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from ..work_context import load_verified_artifact
    refs = list(dict.fromkeys(str(r).strip() for r in (upstream_rungs or []) if str(r).strip()))
    if len(refs) > 20:
        raise TypeError("at most 20 upstream rung artifacts may be linked")
    loaded: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    seen_rungs: set[str] = set()
    for ref in refs:
        payload, _ = load_verified_artifact(ctx, ref)
        if not isinstance(payload, dict) or payload.get("kind") != "project_rung" or payload.get("rung") not in _PROJECT_RUNGS:
            raise TypeError(f"{ref!r} is not a valid project_rung artifact")
        seen_rungs.add(payload["rung"])
        loaded.append({"artifact": ref, "rung": payload["rung"], "project": payload.get("project"),
                       "component_id": payload.get("component_id"), "revision": payload.get("source_revision")})
        for src in payload.get("_access_sources", []):
            if src not in sources:
                sources.append(src)
    missing = [r for r in required_rungs if r not in seen_rungs]
    if missing:
        raise TypeError(f"missing required verified upstream rung(s): {', '.join(missing)}")
    return loaded, sources


def _verified_project_read_source(ctx: Context, project: str, locator: str) -> tuple[str, dict[str, Any]] | None:
    if not locator.startswith("project:"):
        return None
    rel = locator[len("project:"):]
    from .browse import STRUCTURAL_DOT_DIRS
    from ..credentials import credential_path
    root = _project_root(ctx, project)
    target = (root / rel).resolve()
    if credential_path(rel) or credential_path(target) or root not in target.parents or not target.is_file():
        raise Refusal("EVIDENCE_QUOTE_VERIFIED", f"project evidence locator {locator!r} is outside the project or missing")
    if any(part in STRUCTURAL_DOT_DIRS or part == "librarian-app" for part in target.relative_to(root).parts):
        raise Refusal("EVIDENCE_QUOTE_VERIFIED", f"project evidence locator {locator!r} points to restricted state")
    import os
    norm_rel = target.relative_to(root).as_posix()
    root_sha256 = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf8")).hexdigest()
    offset = 0
    if ctx.session:
        events = _store(ctx).events(ctx.session)
        pages = [e for e in events if e.get("type") == "project_page_returned"
                 and e.get("project") == project and e.get("path") == norm_rel
                 and e.get("root_sha256") == root_sha256]
        if not pages:
            raise Refusal("EVIDENCE_QUOTE_VERIFIED", f"read {locator!r} with read_project in this session before citing it")
        offset = int(pages[-1].get("offset") or 0)
    args = {"project": project, "path": norm_rel, "offset": offset}
    verify_ctx = replace(ctx, session=None)
    read = REGISTRY.call("read_project", args, verify_ctx)
    if "error" in read or read.get("structured_result_withheld"):
        raise Refusal("WORK_ARTIFACT_ACCESS", f"cannot verify {locator!r} under current project access")
    return str(read.get("sha256") or ""), {"tool": "read_project", "arguments": args}


@tool("record_project_rung", tier="contribute", effect="write", scope="library", needs_projects=True,
      card=Card("Record a durable, provenance-bound GA-08 native ladder rung (purpose, impact/counterfactual, or synthesis)",
                "after reading project_map and read_project pages for a selected component",
                "Keeps observations, interpretations and counterfactuals distinct, pins revision/map/page evidence, and revalidates access on reopening."))
def record_project_rung(ctx: Context,
                        rung: Literal["component_purpose", "impact_and_counterfactual", "application_synthesis_patterns"],
                        project: str, component_id: str, claims: list[dict],
                        coverage: dict, omissions: list[str], uncertainty: str,
                        derivation_links: list[str] | None = None, component_offset: int = 0) -> dict:
    """Persist Rung 3, 4, or 5 of the native repository-to-offering ladder with fail-closed lineage."""
    from .. import __version__
    from ..work_context import Artifacts
    if rung not in _PROJECT_RUNGS:
        raise TypeError(f"rung must be one of {_PROJECT_RUNGS}")
    if not str(project).strip() or not str(component_id).strip():
        raise TypeError("project and exact component_id are required")
    if type(component_offset) is not int or component_offset < 0:
        raise TypeError("component_offset must be a non-negative integer")
    if not isinstance(claims, list) or not claims:
        raise TypeError("claims must be a non-empty list keeping observation, interpretation and counterfactual distinct")
    if not isinstance(coverage, dict) or not coverage:
        raise TypeError("coverage must be a non-empty dictionary describing examined scope")
    if not isinstance(omissions, list) or not all(isinstance(o, str) for o in omissions):
        raise TypeError("omissions must be a list of strings (may be empty)")
    if not isinstance(uncertainty, str) or not uncertainty.strip():
        raise TypeError("uncertainty must be a non-empty string")
    args = {"project": project, "component_offset": component_offset, "limit": 60}
    mapped = REGISTRY.call("project_map", args, replace(ctx, session=None))
    if "error" in mapped or mapped.get("structured_result_withheld"):
        return mapped
    freshness = mapped.get("source_freshness")
    if not isinstance(freshness, dict) or freshness.get("state") not in ("current", "partial"):
        raise TypeError(f"{project!r} has unknown source freshness; scan again before recording rung")
    selected = [row for row in mapped.get("components", []) if row.get("id") == component_id]
    if len(selected) != 1:
        raise TypeError(f"component {component_id!r} is not on this project_map page")
    required_rungs = ("component_purpose", "impact_and_counterfactual") if rung == "application_synthesis_patterns" else ()
    upstream_meta, access_sources = _validate_upstream_rungs(ctx, derivation_links, required_rungs=required_rungs)
    pinned_map = {"tool": "project_map", "arguments": {**args, "snapshot": mapped["snapshot"], "root_sha256": mapped["root_sha256"]}}
    if pinned_map not in access_sources:
        access_sources.append(pinned_map)
    allowed_upstream = {item["artifact"] for item in upstream_meta}
    relation_tokens = {f"{r.get('kind')}:{r.get('source')}->{r.get('target')}" for r in mapped.get("relations", [])}
    normalized_claims: list[dict[str, Any]] = []
    seen_kinds: set[str] = set()
    read_digests: dict[str, str] = {}
    for idx, item in enumerate(claims, 1):
        if not isinstance(item, dict):
            raise TypeError(f"claim {idx} must be an object")
        kind = str(item.get("kind") or "").strip()
        statement = str(item.get("statement") or "").strip()
        locators = item.get("evidence_locators")
        if kind not in _CLAIM_KINDS or not statement:
            raise TypeError(f"claim {idx}: requires kind in {_CLAIM_KINDS} and non-empty statement")
        if not isinstance(locators, list) or not locators or not all(isinstance(loc, str) and loc.strip() for loc in locators):
            raise TypeError(f"claim {idx}: requires non-empty evidence_locators")
        seen_kinds.add(kind)
        for loc in locators:
            loc = loc.strip()
            if loc in (component_id, mapped["snapshot"]) or loc in relation_tokens or loc in allowed_upstream:
                continue
            verified = _verified_project_read_source(ctx, mapped["project"], loc)
            if verified is not None:
                sha_hex, read_src = verified
                read_digests[loc] = sha_hex
                if read_src not in access_sources:
                    access_sources.append(read_src)
                continue
            raise TypeError(f"claim {idx}: unverified locator {loc!r}")
        normalized_claims.append({"kind": kind, "statement": statement, "evidence_locators": [str(l).strip() for l in locators]})
    if rung == "component_purpose" and not ({"observation", "interpretation"} & seen_kinds):
        raise TypeError("component_purpose requires at least one observation or interpretation claim")
    if rung == "impact_and_counterfactual" and not ({"counterfactual", "interpretation"} & seen_kinds):
        raise TypeError("impact_and_counterfactual requires at least one counterfactual or interpretation claim")
    actor = str(ctx.extras.get("caller_kind") or ctx.extras.get("agent_profile") or ctx.tier)
    payload = {
        "schema_version": 1, "kind": "project_rung", "rung": rung,
        "project": mapped["project"], "component_id": component_id, "component": selected[0],
        "source_revision": mapped["revision"], "root_sha256": mapped["root_sha256"],
        "map_snapshot": mapped["snapshot"], "scanned_at": mapped.get("scanned_at"),
        "producer": {"tool": "record_project_rung", "actor": actor, "core_version": __version__},
        "coverage": coverage, "omissions": omissions, "uncertainty": uncertainty.strip(),
        "derivation_links": [item["artifact"] for item in upstream_meta],
        "upstream_rungs": upstream_meta,
        "source_digests": read_digests,
        "epistemic_counts": {k: sum(1 for c in normalized_claims if c["kind"] == k) for k in _CLAIM_KINDS},
        "claims": normalized_claims,
    }
    ref = Artifacts(ctx.vault).put(payload, access_sources=access_sources)
    if ctx.session:
        _event(ctx, {"type": "project_rung", "rung": rung, "project": mapped["project"],
                     "component_id": component_id, "artifact": ref, "revision": mapped["revision"],
                     "map_snapshot": mapped["snapshot"]})
    return {"artifact": ref, "rung": rung, "project": mapped["project"], "component_id": component_id,
            "revision": mapped["revision"], "map_snapshot": mapped["snapshot"],
            "root_sha256": mapped["root_sha256"], "derivation_links": payload["derivation_links"],
            "epistemic_counts": payload["epistemic_counts"]}


@tool("compare_project_components", tier="contribute", effect="write", scope="library", needs_projects=True,
      card=Card("Compare two explicitly selected project-map components",
                "assessing a specific source component against a selected target project",
                "Reads one bounded map page per project. Results are structural observations, not proof of functional equivalence."))
def compare_project_components(ctx: Context, source_project: str, source_component: str,
                               target_project: str, target_component: str,
                               source_offset: int = 0, target_offset: int = 0,
                               upstream_rungs: list[str] | None = None) -> dict:
    from ..work_context import Artifacts
    if not all(str(value).strip() for value in (source_project, source_component, target_project, target_component)):
        raise TypeError("name both projects and both exact component IDs")
    if source_project.casefold() == target_project.casefold():
        raise TypeError("select two distinct projects")
    if min(source_offset, target_offset) < 0:
        raise TypeError("component offsets must be nonnegative")
    upstream_meta, upstream_sources = _validate_upstream_rungs(ctx, upstream_rungs) if upstream_rungs else ([], [])
    observations, access_sources = [], list(upstream_sources)
    for project, component, offset in ((source_project, source_component, source_offset),
                                       (target_project, target_component, target_offset)):
        args = {"project": project, "component_offset": offset, "limit": 60}
        result = REGISTRY.call("project_map", args, ctx)
        if "error" in result or result.get("structured_result_withheld"):
            return result
        freshness = result.get("source_freshness")
        if not isinstance(freshness, dict) or freshness.get("state") not in ("current", "partial"):
            raise TypeError(f"{project!r} has unknown source freshness; scan again before comparing")
        selected = [row for row in result.get("components", []) if row.get("id") == component]
        if len(selected) != 1:
            raise TypeError(f"component {component!r} is not on the selected map page; page through project_map first")
        pinned = {**args, "snapshot": result["snapshot"], "root_sha256": result["root_sha256"]}
        access_sources.append({"tool": "project_map", "arguments": pinned})
        observations.append({"project": result["project"], "component": selected[0],
            "revision": result["revision"], "snapshot": result["snapshot"],
            "root_sha256": result["root_sha256"], "scanned_at": result.get("scanned_at"), "coverage": result.get("coverage"), "source_freshness": result.get("source_freshness"),
            "component_offset": offset, "total_components": result["total"],
            "relations": result.get("relations", []), "total_relations": result["relations_total"],
            "next_relation_offset": result.get("next_relation_offset")})
    first, second = (row["component"] for row in observations)
    payload = {"schema_version": 1, "kind": "selected_project_components", "observations": observations,
               "comparison": {"same_kind": first.get("kind") == second.get("kind"),
                              "same_name": first.get("name") == second.get("name")},
               **({"derivation_links": [item["artifact"] for item in upstream_meta],
                   "upstream_rungs": upstream_meta} if upstream_meta else {}),
               "limitations": ["Static observations only; matching names or kinds do not establish functional equivalence.",
                               "Relations are bounded to the returned page; unreturned relations are not absent."]}
    reference = Artifacts(ctx.vault).put(payload, access_sources=access_sources)
    return {"artifact": reference, "comparison": payload["comparison"], "limitations": payload["limitations"]}


@tool("compare_repository_to_project", tier="contribute", effect="write", scope="library", needs_projects=True,
      card=Card("Compare a native repository extraction plan with one selected project component",
                "assessing a catalogued repository capability against an explicit target project",
                "The result is bounded static evidence, not a functional-equivalence or suitability verdict."))
def compare_repository_to_project(ctx: Context, source: str, seed: str, target_project: str,
                                  target_component: str, target_offset: int = 0,
                                  upstream_rungs: list[str] | None = None) -> dict:
    from ..work_context import Artifacts
    if not all(str(value).strip() for value in (source, seed, target_project, target_component)) or target_offset < 0:
        raise TypeError("name a repository, seed, target project and exact component; offset must be nonnegative")
    upstream_meta, upstream_sources = _validate_upstream_rungs(ctx, upstream_rungs) if upstream_rungs else ([], [])
    plan_args = {"source": source, "seed": seed, "max_files": 20, "max_chars": 80000}
    plan = REGISTRY.call("extract_plan", plan_args, ctx)
    if "error" in plan or plan.get("structured_result_withheld"):
        return plan
    if plan.get("closure") != "static-resolved" or not plan.get("steps"):
        raise TypeError("a nonempty native dependency-closed extraction plan is required")
    map_args = {"project": target_project, "component_offset": target_offset, "limit": 60}
    target = REGISTRY.call("project_map", map_args, ctx)
    if "error" in target or target.get("structured_result_withheld"):
        return target
    if (target.get("source_freshness") or {}).get("state") not in ("current", "partial"):
        raise TypeError("target source freshness is unknown; scan it again")
    selected = [row for row in target.get("components", []) if row.get("id") == target_component]
    if len(selected) != 1:
        raise TypeError("target component is not on this page; page through project_map first")
    sources = [*upstream_sources,
               {"tool": "extract_plan", "arguments": {**plan_args, "expected_plan_token": plan["plan_token"]}},
               {"tool": "project_map", "arguments": {**map_args, "snapshot": target["snapshot"],
                                                        "root_sha256": target["root_sha256"]}}]
    artifact = {"kind": "repository_target_comparison", "schema_version": 1,
                "repository": {key: plan.get(key) for key in ("source", "seed", "revision", "plan_token", "steps", "unresolved", "dynamic_imports", "omitted", "oversized_groups", "closure")},
                "target": {"project": target["project"], "component": selected[0], "revision": target["revision"],
                           "root_sha256": target["root_sha256"], "snapshot": target["snapshot"],
                           "coverage": target.get("coverage"), "source_freshness": target.get("source_freshness")},
                **({"derivation_links": [item["artifact"] for item in upstream_meta],
                    "upstream_rungs": upstream_meta} if upstream_meta else {}),
                "limitations": ["Static observations only; no functional equivalence, purpose or impact verdict is inferred.",
                                "Repository extraction and target map coverage are bounded; omissions are not absence."]}
    reference = Artifacts(ctx.vault).put(artifact, access_sources=sources)
    return {"artifact": reference, "limitations": artifact["limitations"]}


# -------------------------------------------------------------------- needs

def _note_classification(ctx: Context, row: Any, fm: dict[str, Any]) -> dict[str, str]:
    from ..access import PURPOSE_AUTHORSHIP, _native_authorship
    from ..folder_review import decision_for
    purpose = str(fm.get("purpose") or "")
    stratum = str(fm.get("stratum") or "")
    authorship = str(fm.get("authorship") or "")
    rel_file = str(fm.get("file") or (row["path"] if row is not None else ""))
    if ctx is not None and getattr(ctx, "vault", None) is not None and rel_file:
        p = Path(rel_file)
        path = p if p.is_absolute() else ctx.vault.root / p
        decision = decision_for(ctx.vault, path)
        if decision:
            purpose = purpose or str(decision.get("purpose") or "")
            authorship = authorship or str(decision.get("authorship") or PURPOSE_AUTHORSHIP.get(purpose) or "")
        if not authorship:
            authorship = str(_native_authorship(ctx, rel_file) or "")
    if not stratum and authorship:
        stratum = authorship
    out = {"source_kind": str(fm.get("kind") or "source")}
    if purpose:
        out["purpose"] = purpose
    if stratum:
        out["stratum"] = stratum
    if authorship:
        out["authorship"] = authorship
    return out


def _in_corpus(vault, engine, corpus: dict[str, Any], *, name: str = "", row: Any = None,
               staged_item: dict[str, Any] | None = None, handle: str = "") -> bool:
    """True when a candidate (accepted note, staged item, or graph handle) belongs to `corpus`."""
    if not corpus:
        return True
    if staged_item is not None and not corpus.get("include_unaccepted", True):
        return False
    names: set[str] = set()
    handles: set[str] = set()
    paths: set[str] = set()
    if name:
        names.add(name.strip().casefold())
    if handle:
        handles.add(handle.strip().casefold())
    if row is not None:
        names.add(str(row["name"]).strip().casefold())
        paths.add(str(row["path"]).replace("\\", "/").strip("/").casefold())
        try:
            fm = json.loads(row["frontmatter"] or "{}")
        except ValueError:
            fm = {}
        for key in ("graph_paper",):
            if fm.get(key):
                handles.add(str(fm[key]).strip().casefold())
        for key in ("file", "file_markdown", "folder"):
            if fm.get(key):
                paths.add(str(fm[key]).replace("\\", "/").strip("/").casefold())
    if staged_item is not None:
        for key in ("id", "name", "title"):
            if staged_item.get(key):
                names.add(str(staged_item[key]).strip().casefold())
        pub = (staged_item.get("processing") or {}).get("publication") or {}
        if pub.get("cite_as"):
            handles.add(str(pub["cite_as"]).strip().casefold())
        if staged_item.get("graph_paper"):
            handles.add(str(staged_item["graph_paper"]).strip().casefold())
        for key in ("file", "clean_file", "file_markdown", "folder"):
            if staged_item.get(key):
                paths.add(str(staged_item[key]).replace("\\", "/").strip("/").casefold())
    wanted_sources = {s.casefold() for s in corpus.get("sources") or []}
    if (names | handles) & wanted_sources:
        return True
    wanted_graphs = {g.casefold() for g in corpus.get("graphs") or []}
    if wanted_graphs:
        for h in handles:
            if h.partition("/")[0] in wanted_graphs:
                return True
        if staged_item is not None:
            gid = str(((staged_item.get("processing") or {}).get("publication") or {}).get("graph_id") or "")
            if gid.casefold() in wanted_graphs:
                return True
    wanted_folders = [str(f).replace("\\", "/").strip("/").casefold()
                      for f in corpus.get("folders") or [] if str(f).strip()]
    for folder in wanted_folders:
        for p in paths:
            if p == folder or p.startswith(folder + "/") or f"/{folder}/" in f"/{p}/":
                return True
    return False


def _staged_source_text(ctx: Context, item: dict[str, Any]) -> str:
    """Source-passage text for a staged read-but-unaccepted paper (excludes summary cards)."""
    from .. import deep_read
    parts: list[str] = []
    if ctx.vault is not None:
        _, units = deep_read.source(ctx.vault, item)
        parts.extend(u for _, u in units if u)
        ids = {str(ref.get("id") or "") for ref in (item.get("evidence") or []) if isinstance(ref, dict)}
        url = str(item.get("canonical_url") or "")
        for record in EvidenceStore(ctx.vault).iter():
            if record.id in ids or (url and record.source == url):
                parts.extend(str(v) for v in record.payload.values() if isinstance(v, str))
    return "\n".join(parts)


def _staged_corpus_candidates(ctx: Context, corpus: dict[str, Any], queries: list[str],
                              seen_sources: set[str]) -> list[dict[str, Any]]:
    """Find eligible read-but-unaccepted staged papers matching corpus and query terms."""
    from ..staging import StagingStore
    if corpus and not corpus.get("include_unaccepted", True):
        return []
    out: list[dict[str, Any]] = []
    q_terms = {t.lower() for q in queries for t in terms_from(q)}
    for item in StagingStore(ctx.vault).items(kind="source"):
        if not is_read_unaccepted(item):
            continue
        if corpus and not _in_corpus(ctx.vault, None, corpus, staged_item=item):
            continue
        name = str(item.get("name") or item["id"])
        if name in seen_sources or any(o["source"] == name for o in out):
            continue
        haystack = " ".join([
            name, str(item.get("title") or ""), str(item.get("topic") or ""),
            _staged_source_text(ctx, item),
        ]).lower()
        if q_terms and not any(t in haystack for t in q_terms):
            continue
        pub = (item.get("processing") or {}).get("publication") or {}
        out.append({
            "source": name,
            "staged_id": item["id"],
            "acceptance_state": "unaccepted/read",
            "classification": staged_classification(ctx, item),
            "source_locator": str(item.get("clean_file") or item.get("file") or f"staged:{item['id']}"),
            **({"cite_as": str(pub["cite_as"])} if pub.get("cite_as") else {}),
            "why": f"read-but-unaccepted corpus paper ({item.get('status')})",
        })
    return out


@tool("open_brief", tier="contribute", effect="write", phases=("need", "map"),
      card=Card("State one question, its constraints and corpus, and whether it needs a cross-project comparison",
                "the Need phase", "A brief without a disqualifier becomes a question for "
                                  "the person, not a refusal"))
def open_brief(ctx: Context, need: str, disqualifiers: list[str] | None = None,
               constraints: dict | None = None, topic: str = "",
               corpus: list[str] | dict | str | None = None,
               compare_projects: bool = False) -> dict:
    session = _session(ctx)
    topic = _brief_topic(session, topic)
    corpus_spec = normalize_corpus(corpus)
    gateway = IndexGateway(ctx)
    project_fm: dict[str, Any] = {}
    if session.project:
        path = ctx.vault.project_note(session.project)
        if not path.exists():
            # A session can name a project whose note was never written (seen
            # 2026-09-30): say so, with the remedy, rather than crash.
            raise TypeError(f"this session's project {session.project!r} has no Project note "
                            f"yet. create_project is offered in Frame: "
                            f"advance(target='frame'), create_project(name={session.project!r}, "
                            f"...), then advance back - or update_plan(fields={{'project': ''}}) "
                            f"to work without one")
        project_fm = notes.load(path).frontmatter
    merged = {**(project_fm.get("constraints") or {}), **(constraints or {})}
    bounds = gateway.run(lambda engine: Constraints.of(merged, engine.permitted_axes("source")).values)
    standing = [d for d in project_fm.get("disqualifiers") or [] if d]
    stated = [d.strip() for d in disqualifiers or [] if d.strip()]
    applied = ""
    if not stated and not standing:
        # Asked once per thread, not once per brief (2026-10-03: five briefs, five times
        # the same question, the same answer): what the person said earlier in this thread
        # - an answered disqualifier question, or an earlier brief's disqualifiers - holds.
        earlier = _thread_disqualifiers(session)
        if earlier:
            stated, applied = earlier, "the person's earlier answer in this thread"
        elif _thread_said_none(session):
            # "none" is an answer: asking again for every brief (three briefs, three identical
            # cards) made the gate noise. A brief with no disqualifier proceeds.
            applied = "the person's earlier answer in this thread: none"
        else:
            short = need if len(need) <= 140 else need[:137].rstrip() + "..."
            return {**_ask(ctx, f"Before the librarian searches for: {short!r}. Is there anything a result "
                                f"should rule out: something it must not assume, require or depend on (a paid "
                                f"account, prior knowledge you lack, a particular tool)? Answer \"none\" if "
                                f"there is nothing. (BRIEF_REQUIRED)", "disqualifier"),
                    "brief_opened": False}
    if corpus_spec and not corpus_spec.get("graphs"):
        from ..staging import StagingStore

        has_indexed = gateway.run(lambda engine: any(
            _in_corpus(ctx.vault, engine, corpus_spec, row=row)
            for row in engine.index.conn.execute(
                "SELECT name, path, frontmatter FROM note WHERE shape = 'source'")))
        has_staged = not has_indexed and corpus_spec.get("include_unaccepted", True) and any(
            is_read_unaccepted(item) and _in_corpus(ctx.vault, None, corpus_spec, staged_item=item)
            for item in StagingStore(ctx.vault).items(kind="source"))
        if not (has_indexed or has_staged):
            return {"brief_opened": False, "already_held": [], "corpus": corpus_spec,
                    "corpus_warning": "Nothing matched this corpus. Supply exact note names, vault "
                                      "folders or graph:<label>; separate multiple entries with semicolons."}
    search_limit = 25 if corpus_spec else 5
    verdict = gateway.run(lambda engine: {
        **search(engine, need, "donor", merged, limit=search_limit).to_dict(),
        "corpus_rows": {},
    })
    results = verdict["results"]
    if corpus_spec:
        results = gateway.run(lambda engine: [
            r for r in results
            if _in_corpus(ctx.vault, engine, corpus_spec, name=r["name"],
                          row=engine.index.note_row(r["name"]))
        ])[:5]
        held_names = [r["name"] for r in results]
        for staged_hit in _staged_corpus_candidates(ctx, corpus_spec, [need], set(held_names)):
            if staged_hit["source"] not in held_names and len(held_names) < 5:
                held_names.append(staged_hit["source"])
    else:
        held_names = [r["name"] for r in results[:5]]
    # A person's own wording rarely matches the field's vocabulary; let the
    # clerk translate it once, up front, so the first research_round has
    # better queries to start from than the need's own phrasing (V1's
    # search_queries - degrades to the need itself if nothing usable comes
    # back, never blocking the brief on it).
    drafted = clerk.run([clerk.queries(need)], clerk_endpoint(ctx),
                        ctx.vault.work("queue") / "clerk")[0]
    suggested = [str(q).strip() for q in drafted.value.get("queries", [])
                if drafted.ok and str(q).strip()] or [need]
    brief_id = f"B{len(session.briefs) + 1}"
    _event(ctx, {"type": "brief", "id": brief_id, "need": need, "topic": topic,
                 "disqualifiers": stated + [d for d in standing if d not in stated],
                 "constraints": {a: list(v) for a, v in bounds.items()},
                 "verdict": verdict["verdict"], "suggested_queries": suggested,
                 "held": held_names,
                 "compare_projects": bool(compare_projects),
                 **({"corpus": corpus_spec} if corpus_spec else {})})
    manifest = compile_research_manifest(ctx.vault, _session(ctx))
    _event(ctx, {"type": "research_manifest", "manifest": manifest})
    # F-B4-39: a corpus written as prose ("... notes in Sources/") became a folder that
    # matched nothing, and the thread learned it only at judge, where every note was out of
    # scope. Say so when the brief opens, while the corpus is cheap to restate.
    corpus_warning = (
        {"corpus_warning": "nothing the library holds matched this corpus for this need. A "
                           "corpus lists vault folders (Sources/Research), note names, or "
                           "graph:<label>, as a list or separated by ';'. Restate it now if "
                           "it was meant to cover notes you have seen; research and judge "
                           "keep only what is inside it"}
        if corpus_spec and not held_names else {})
    return {"brief": brief_id, "topic": topic, "verdict": verdict["verdict"],
            **({"disqualifiers_from": applied} if applied else {}),
            **({"corpus": corpus_spec} if corpus_spec else {}), **corpus_warning,
            "manifest_budget": manifest,
            "already_held": held_names,
            **({"comparison_gap": "G6 federated comparison is not available. A bounded native comparison with an explicitly selected target remains a separate open capability; this brief does not establish it."}
               if compare_projects else {}),
            "coverage": verdict["coverage"].get("sentence", ""),
            "suggested_queries": suggested}


def _brief_topic(session, topic: str) -> str:
    """The asked topic a new brief answers: one of the plan's topics, or the only one still
    without a brief. With no topics recorded, the brief is its own topic."""
    topics = session.topics()
    if not topics:
        return topic.strip()
    taken = {b.topic.casefold() for b in session.briefs.values() if b.topic}
    if topic.strip():
        hit = [t for t in topics if t.casefold() == topic.strip().casefold()] or \
              [t for t in topics if t.casefold().startswith(topic.strip().casefold())]
        if len(hit) == 1:
            return hit[0]
        raise TypeError(f"topic {topic!r} is not one of the asked topics {topics}; add it with "
                        f"update_plan(fields={{'topics': [...]}}) first")
    free = [t for t in topics if t.casefold() not in taken]
    if len(free) == 1:
        return free[0]
    raise TypeError(f"say which asked topic this brief answers: topic= one of {free or topics}")


@tool("close_brief", tier="contribute", effect="write", phases=("judge", "synthesise", "check_out"),
      resolve={"brief": "brief"},
      card=Card("Close a brief with its coverage verdict and what was decided about it",
                "a need is settled",
                "covered: kept sources answer it; partial: some of it is answered; gap: the "
                "library (and the search) could not answer it - say what is missing in the "
                "note. A research task is complete only when every brief has one"))
def close_brief(ctx: Context, brief: str, coverage: Literal["covered", "partial", "gap"],
                note: str) -> dict:
    session = _session(ctx)
    if brief not in session.briefs:
        raise TypeError(f"no brief {brief!r}; briefs: {sorted(session.briefs)}")
    row = next(r for r in session.coverage() if r["brief"] == brief)
    if coverage == "covered" and not row["kept"]:
        raise TypeError(f"{brief} has no kept source{' (only context)' if row['context'] else ''}"
                        f": say partial or gap, and what is missing")
    if coverage != "covered" and not note.strip():
        raise TypeError(f"a {coverage} verdict names what is missing, in the note")
    _event(ctx, {"type": "brief_closed", "id": brief, "coverage": coverage, "note": note})
    return {"closed": brief, "coverage": coverage}


# ------------------------------------------------------------------- search

@tool("research_round", tier="contribute", effect="write", phases=("search",),
      resolve={"brief": "brief"},
      card=Card("Run one research round: the queries, against the catalogue first",
                "the Search phase; the queries come from the last checkpoint, not the "
                "original wording",
                "New results become candidates. `brief` is the ID open_brief returned - "
                "brief='B1' - never its sentence. outside=true also searches GitHub, arXiv "
                "and the web; screen=N reads and screens up to N of those finds against the "
                "brief and queues the ones not contradicted, with their context"))
def research_round(ctx: Context, queries: list[str], brief: str = "", limit: int = 8,
                   outside: bool = False, screen: int = 0) -> dict:
    session = _session(ctx)
    if not queries:
        raise TypeError("a round needs at least one query")
    if brief and brief not in session.briefs:
        raise TypeError(f"no brief {brief!r}; briefs: {sorted(session.briefs)}")
    if screen and not (outside and brief):
        raise TypeError("screening outside finds needs outside=true and the brief they are "
                        "screened against")
    target_brief = (session.briefs[brief] if brief
                    else (next(iter(session.briefs.values())) if len(session.briefs) == 1 else None))
    corpus_spec = dict(target_brief.corpus) if target_brief is not None and target_brief.corpus else {}
    if corpus_spec and outside:
        raise TypeError(f"brief {target_brief.id} is scoped to a corpus; outside=True is "
                        "not allowed for corpus-only research")
    gateway = IndexGateway(ctx)
    constraints = dict(session.briefs[brief].constraints) if brief else {}
    scope = " ".join([session.question, session.briefs[brief].need if brief else "",
                      *queries])
    model_research = re.search(
        r"\b(?:large language models?|llms?|deepinfra|model providers?|"
        r"model capabilities|chat models?|inference)\b", scope, re.IGNORECASE)
    # Model-profile notes are left out of ordinary research, but *after* ranking:
    # passed as a `kind` constraint, search lists every note that satisfies it
    # even with no term matched, flooding each round with the whole library.
    skip_models = "kind" not in constraints and not model_research
    seen_vocab = {w for r in session.rounds for w in r.get("vocabulary", [])}
    seen_vocab |= {t.lower() for q in queries for t in terms_from(q)}
    for r in session.rounds:
        seen_vocab |= {t.lower() for q in r.get("queries", []) for t in terms_from(q)}
    new, vocabulary, per_query, excluded_corpus = [], [], [], []
    search_limit = max(limit * 5, 50) if corpus_spec else limit
    for query in queries[:6]:
        response = gateway.run(lambda engine: search(engine, query, "donor", constraints, limit=search_limit).to_dict())
        names = []
        for result in response["results"]:
            if skip_models and str(result["fields"].get("kind", "")) == "model":
                continue
            if not response["matched"]:
                break               # listed only for passing the constraints: not a find
            if corpus_spec:
                in_scope = gateway.run(lambda engine, n=result["name"]: _in_corpus(
                    ctx.vault, engine, corpus_spec, name=n, row=engine.index.note_row(n)))
                if not in_scope:
                    if result["name"] not in excluded_corpus:
                        excluded_corpus.append(result["name"])
                    continue
            if len(names) >= limit:
                continue
            names.append({"name": result["name"], "why": result["why"]})
            if result["name"] not in session.candidates and \
                    result["name"] not in {c["source"] for c in new}:
                new.append({"source": result["name"], "brief": brief, "query": query,
                            "acceptance_state": "accepted"})
            for word in terms_from(f"{result['fields'].get('title', '')} "
                                   f"{result['fields'].get('topic', '')}"):
                low = word.lower()
                if low not in seen_vocab and low not in vocabulary and not low.isdigit():
                    vocabulary.append(low)
        if corpus_spec:
            seen_names = set(session.candidates) | {c["source"] for c in new}
            for staged_hit in _staged_corpus_candidates(ctx, corpus_spec, [query], seen_names):
                if len(names) >= limit:
                    break
                names.append({"name": staged_hit["source"], "why": staged_hit["why"],
                              "acceptance_state": staged_hit["acceptance_state"],
                              "classification": staged_hit["classification"],
                              "source_locator": staged_hit["source_locator"]})
                new.append({**staged_hit, "brief": brief, "query": query})
        entry = {"query": query, "verdict": response["verdict"], "results": names}
        if response["verdict"] in ("uncovered", "thin") and not corpus_spec:
            # The catalogue does not cover it: say what the library's own working documents hold,
            # as leads to read, not Sources to decide (2026-11-18: before promotion, rounds saw
            # only folder stubs while the documents themselves sat indexed and unsearched).
            work = gateway.run(lambda engine: search(engine, query, "workspace", None, limit=min(limit, 5)).to_dict())
            leads = [{"name": r["name"], "why": r.get("why", "")} for r in work.get("results") or []]
            if leads:
                entry["workspace"] = leads
        if outside:
            entry["outside"] = _outside(ctx, query, limit, seen_vocab, vocabulary, new, brief)
        per_query.append(entry)
    n = len(session.rounds) + 1
    screened = [_screen_find(ctx, find, session, brief, n)
                for find in [c for c in new if c.get("outside")][:max(0, min(screen, 10))]]
    _event(ctx, {"type": "round", "n": n, "queries": queries[:6],
                 "new": [c for c in new if not c.get("outside")],
                 "vocabulary": vocabulary[:40],
                 "outside_found": [c for c in new if c.get("outside")],
                 "outside": "searched" if outside else "not searched (outside=false)",
                 **({"screened": [{k: f[k] for k in ("ref", "verdict")} for f in screened]}
                    if screened else {})})
    queued = [f for f in screened if f.get("queued")]
    return {"round": n, "new_candidates": [c["source"] for c in new if not c.get("outside")],
            **({"excluded_out_of_corpus": excluded_corpus} if excluded_corpus else {}),
            "outside_found": [{k: c[k] for k in ("ref", "title", "description")}
                              for c in new if c.get("outside")],
            "new_vocabulary": vocabulary[:40], "queries": per_query,
            **({"screened": screened, "queued": len(queued)} if screened else {}),
            "next": (f"{len(queued)} screened find(s) queued with this brief: intake_run "
                     f"captures them and adds them to this session undecided" if queued else
                     "ingest(ref, brief) the outside finds worth screening, or run the round "
                     "with screen=N; they become candidates when staged") if outside else ""}


def _screen_find(ctx: Context, find: dict, session, brief: str, round_n: int) -> dict:
    """One outside find, read (the page, where it is one) and screened against the brief's
    need and disqualifiers; queued with that brief unless the screen found a stated
    contradiction. The read is not charged to the session: it is this round's own work."""
    from .. import intake
    ref, text = find["ref"], f"{find.get('title', '')}\n{find.get('description', '')}"
    b = session.briefs[brief]
    shelved = _shelved(ctx.vault, ref, b.need)
    if shelved:                     # V1's shelf: screened once for this need, not paid twice
        return {"ref": ref, "title": find.get("title", ""), "verdict": shelved["verdict"],
                "reason": f"already screened {shelved['at'][:10]}: {shelved['reason']}",
                "shelved": True}
    looked = Context(tier=ctx.tier, vault=ctx.vault, extras=ctx.extras)
    if re.match(r"^https?://", ref):
        page = REGISTRY.call("read_url", {"url": ref, "max_chars": 6000}, looked)
        if page.get("text"):
            text = f"{page.get('title', '')}\n{page['text']}"
    result = clerk.run([clerk.screen(text, b.need, b.disqualifiers)], clerk_endpoint(ctx),
                       ctx.vault.work("queue") / "clerk")[0]
    verdict = str(result.value.get("verdict")) if result.ok else "not screened"
    reason = str(result.value.get("reason", "")) if result.ok else \
        f"no clerk answered ({result.status}); intake screens it at capture"
    out = {"ref": ref, "title": find.get("title", ""), "verdict": verdict, "reason": reason}
    if result.ok:
        _shelve(ctx.vault, ref, b.need, verdict, reason)
    if verdict == "reject":
        return out
    queued = intake.enqueue(ctx.vault, ref, f"round {round_n} ({find.get('query', '')}): "
                            f"screen {verdict}", session.id, session=session.id, brief=brief)
    return {**out, "queued": queued["id"]}


def _outside(ctx: Context, query: str, limit: int, seen_vocab: set[str], vocabulary: list[str],
             new: list[dict], brief: str) -> list[dict]:
    """GitHub and arXiv for one query. Finds are listed, not ingested: the
    model chooses what to screen, and screening is `ingest` with the brief."""
    from .. import scout
    from .intake import _fetcher
    fetcher = _fetcher(ctx)
    session = _session(ctx)
    found: list[dict] = []
    try:
        for item in scout.search_github(query, fetcher, per_page=limit):
            found.append({"ref": item.get("full_name", ""),
                          "title": item.get("full_name", "").replace("/", " - "),
                          "description": item.get("description") or ""})
    except Exception as exc:                                # noqa: BLE001
        found.append({"ref": "", "title": "", "description": f"GitHub search failed: {exc}"})
    try:
        for item in scout.search_arxiv(query, fetcher, limit):
            found.append(item)
    except Exception as exc:                                # noqa: BLE001
        found.append({"ref": "", "title": "", "description": f"arXiv search failed: {exc}"})
    # The open web too, once a real web backend is set up (websearch.py);
    # the keyless Wikipedia fallback is left to web_search, asked for by name.
    from .. import websearch
    if websearch.backend(ctx.vault) != "wikipedia":
        try:
            for item in websearch.search(query, "web", limit, vault=ctx.vault,
                                         fetcher=fetcher)["results"]:
                found.append({"ref": item["url"], "title": item["title"] or item["url"],
                              "description": item["snippet"]})
        except Exception as exc:                            # noqa: BLE001
            found.append({"ref": "", "title": "", "description": f"web search failed: {exc}"})
    known = {c["ref"] for r in session.rounds for c in r.get("outside_found", [])}
    out = []
    for item in found:
        if not item["ref"] or item["ref"] in known or item["ref"] in {c.get("ref") for c in new}:
            continue
        out.append(item)
        new.append({**item, "source": item["title"], "brief": brief, "query": query,
                    "outside": True})
        for word in terms_from(item["title"]):
            low = word.lower()
            if low not in seen_vocab and low not in vocabulary and not low.isdigit():
                vocabulary.append(low)
    return out


def _shelf_path(vault) -> Path:
    return vault.work("queue") / "shelf.jsonl"


def _shelved(vault, ref: str, need: str) -> dict | None:
    """The last screening of `ref` against this exact need, if there was one."""
    path = _shelf_path(vault)
    if not path.is_file():
        return None
    import json as _json
    hit = None
    for line in jsonl_lines(path.read_text(encoding="utf-8")):
        if not line.strip():
            continue
        row = _json.loads(line)
        if row.get("ref") == ref and row.get("need") == need:
            hit = row
    return hit


def _shelve(vault, ref: str, need: str, verdict: str, reason: str) -> None:
    import json as _json
    path = _shelf_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_json.dumps({"ref": ref, "need": need, "verdict": verdict,
                                  "reason": reason[:300], "at": now_iso()},
                                 ensure_ascii=False) + "\n")


@tool("checkpoint", tier="contribute", effect="write", phases=("search",),
      card=Card("Close a round: what was learned, the field's own vocabulary, 2-4 open "
                "sub-threads and the next named targets",
                "after every research_round",
                "The stopping rule is computed here: a round with no new candidates and no "
                "new vocabulary ends the Search phase"))
def checkpoint(ctx: Context, learned: str, subthreads: list[str] | None = None,
               next_targets: list[str] | None = None, vocabulary: list[str] | None = None) -> dict:
    session = _session(ctx)
    if not session.rounds:
        raise TypeError("run a research_round before its checkpoint")
    last = session.rounds[-1]
    if len(session.checkpoints) >= len(session.rounds):
        raise TypeError(f"round {last['n']} already has its checkpoint; run the next round")
    stop = not last.get("new") and not last.get("outside_found") and not last.get("vocabulary")
    subthreads = [s for s in subthreads or [] if s.strip()]
    targets = [t for t in next_targets or [] if t.strip()]
    kept_note = ""
    if len(subthreads) > 4:
        # More named than asked for is not a reason to lose the step (2026-10-02, the last
        # step of a turn): the first four are kept, and the reply says so.
        kept_note = f"named {len(subthreads)} sub-threads; the first 4 are kept"
        subthreads = subthreads[:4]
    if not stop:
        if len(subthreads) < 2:
            raise TypeError(f"name 2-4 open sub-threads (the stopping rule has not fired; "
                            f"{len(subthreads)} named)")
        if not targets:
            raise TypeError("name the next specific target: the next round starts from it")
    _event(ctx, {"type": "checkpoint", "round": last["n"], "learned": learned,
                 "vocabulary": vocabulary or [], "subthreads": subthreads,
                 "next_targets": targets, "stop": stop,
                 "stop_reason": "the last round added no new candidates and no new "
                                "vocabulary" if stop else ""})
    notes_ = [kept_note] if kept_note else []
    if stop and targets:
        # F-B4-9: one empty library round fired the stopping rule while
        # the Lead's own next targets were an outside code graph it had not read yet; it took
        # stop for "done", advanced, and closed the brief a gap with the graph tools offered.
        notes_.append("the stopping rule covers library rounds only, not the targets you "
                      "named: read them with the tools this phase offers (an outside graph's "
                      "search and content tools, read_source_*, web_search) before you "
                      "advance, or say in the synthesis why not")
    # `stop` is the library rule alone. A caller that branches on it must also see whether the
    # targets it named are still open: both are stated, never inferred.
    # Keep the legacy external-only signal conditional on library stop, and expose the general
    # target state independently so continuing the library round cannot hide named work.
    return {"round": last["n"], "stop": stop,
            "library_stop": stop, "targets_outstanding": bool(targets),
            "external_targets_outstanding": bool(stop and targets),
            **({"open_targets": targets} if targets else {}),
            **({"note": "; ".join(notes_)} if notes_ else {})}


CODE_ENTITY_ID = re.compile(r"(?:entity:)+[0-9a-f]{64}")


@tool("add_candidate", tier="contribute", effect="write", phases=("search", "judge"),
      resolve={"source": "note", "brief": "brief"},
      card=Card("Put a catalogued note, project file or exact paper/code graph citation forward",
                "you know evidence a round did not surface",
                "For project files and graph code, copy cite_as from a read in this session and supply a source quote"))
def add_candidate(ctx: Context, source: str, brief: str = "", quote: str = "") -> dict:
    from ..graph_evidence import is_code_handle, is_handle, resolve, verify_observed_code_source
    source = source.strip()
    session = _session(ctx)
    target_brief = (session.briefs.get(brief) if brief
                    else (next(iter(session.briefs.values())) if len(session.briefs) == 1 else None))
    corpus_spec = dict(target_brief.corpus) if target_brief is not None and target_brief.corpus else {}
    if source.startswith("project:"):
        if target_brief is None and (brief or session.briefs):
            raise Refusal("BRIEF_REQUIRED", "Name the brief to which this project evidence belongs")
        project_brief = target_brief.id if target_brief is not None else ""
        if not session.project:
            raise Refusal("SESSION_REQUIRED", "Project citations require a session bound to that project")
        if not quote.strip() or len(quote) > 4000:
            raise Refusal("EVIDENCE_QUOTE_VERIFIED", "Supply a quote of at most 4000 characters from a returned project page")
        if corpus_spec and not _in_corpus(ctx.vault, None, corpus_spec, name=source, handle=source):
            raise Refusal("CORPUS_SCOPE", f"{source!r} is outside brief {target_brief.id}'s corpus")
        existing = session.candidates.get(source)
        if existing is not None and existing.brief != project_brief:
            raise Refusal("CANDIDATE_OTHER_BRIEF", "This citation is already a candidate for another brief")
        evidence = _project_candidate_evidence(ctx, source, quote)
        if not evidence:
            raise Refusal("EVIDENCE_QUOTE_VERIFIED", "Read the current project page in this session and quote its returned text")
        locator = source
        classification = {"source_kind": "project_file"}
        _event(ctx, {"type": "candidate", "source": source, "brief": project_brief,
                     "acceptance_state": "project_file", "classification": classification,
                     "project_evidence": evidence, "source_locator": locator,
                     "refresh_project": bool(existing and existing.project_evidence != evidence)})
        return {"candidate": source, "acceptance_state": "project_file",
                "classification": classification, "source_locator": locator}
    if CODE_ENTITY_ID.fullmatch(source):
        raise Refusal("CODE_ENTITY_NOT_OBSERVED", "Copy the full cite_as returned by the graph, including its label")
    if is_code_handle(source):
        if target_brief is None:
            raise Refusal("BRIEF_REQUIRED", "Name the brief to which this code evidence belongs")
        if corpus_spec and not _in_corpus(ctx.vault, None, corpus_spec, handle=source):
            raise Refusal("CORPUS_SCOPE", f"{source!r} is outside brief {target_brief.id}'s corpus")
        existing = session.candidates.get(source)
        if existing is not None and existing.brief != target_brief.id:
            raise Refusal("CANDIDATE_OTHER_BRIEF", "This citation is already a candidate for another brief")
        evidence = verify_observed_code_source(ctx, source, quote)
        _event(ctx, {"type": "candidate", "source": source, "brief": target_brief.id,
                     "title": evidence["qualified_name"], "acceptance_state": "verified_code_entity",
                     "classification": {"source_kind": "repository_code"},
                     "source_locator": evidence["source_locator"], "code_placement": evidence})
        return {"candidate": source, "acceptance_state": "verified_code_entity", "code_placement": evidence}
    gateway = IndexGateway(ctx)
    if is_handle(source):
        # A paper read in the graph is evidence; its Source note (same
        # name as the graph's title) or eligible read-but-unaccepted staged paper (W-CIT-02)
        # is what a claim's quote is checked against.
        found = resolve(ctx, source)
        if corpus_spec:
            staged_item = find_read_staged(ctx, found["handle"], title=found["title"]) if found.get("staged_id") else None
            row = gateway.run(lambda engine: engine.index.note_row(found["note"])) if found["note"] else None
            if not _in_corpus(ctx.vault, None, corpus_spec, name=found["note"] or found.get("staged_name", ""),
                              row=row, staged_item=staged_item, handle=found["handle"]):
                raise Refusal("CORPUS_SCOPE", f"{found['handle']} is outside brief {target_brief.id}'s corpus")
        if found["note"]:
            row = gateway.run(lambda engine: engine.index.note_row(found["note"]))
            fm = json.loads(row["frontmatter"] or "{}") if row is not None else {}
            cls = _note_classification(ctx, row, fm) if row is not None else {}
            _event(ctx, {"type": "candidate", "source": found["handle"], "brief": brief,
                         "graph": found["graph"], "title": found["title"], "note": found["note"],
                         "provenance": found["provenance"], "acceptance_state": "accepted",
                         "classification": cls})
            return {"candidate": found["handle"], "title": found["title"],
                    "provenance": found["provenance"], "note": found["note"],
                    "acceptance_state": "accepted", "classification": cls}
        if found.get("staged_id"):
            _event(ctx, {"type": "candidate", "source": found["handle"], "brief": brief,
                         "graph": found["graph"], "title": found["title"], "note": "",
                         "staged_id": found["staged_id"],
                         "provenance": found["provenance"],
                         "acceptance_state": found["acceptance_state"],
                         "classification": found["classification"],
                         "source_locator": found["source_locator"]})
            return {"candidate": found["handle"], "title": found["title"],
                    "provenance": found["provenance"], "note": None,
                    "staged_id": found["staged_id"],
                    "acceptance_state": found["acceptance_state"],
                    "classification": found["classification"],
                    "source_locator": found["source_locator"]}
        _event(ctx, {"type": "candidate", "source": found["handle"], "brief": brief,
                     "graph": found["graph"], "title": found["title"], "note": found["note"],
                     "provenance": found["provenance"]})
        return {"candidate": found["handle"], "title": found["title"],
                "provenance": found["provenance"],
                "note": None,
                "warning": "no Source note of this paper in the library yet: it can be kept, "
                           "but a claim cannot quote it"}
    row = gateway.run(lambda engine: engine.index.note_row(source))
    if row is not None:
        if corpus_spec and not _in_corpus(ctx.vault, None, corpus_spec, name=source, row=row):
            raise Refusal("CORPUS_SCOPE", f"{source!r} is outside brief {target_brief.id}'s corpus")
        fm = json.loads(row["frontmatter"] or "{}")
        cls = _note_classification(ctx, row, fm)
        _event(ctx, {"type": "candidate", "source": source, "brief": brief,
                     "acceptance_state": "accepted", "classification": cls})
        return {"candidate": source, "acceptance_state": "accepted", "classification": cls}
    staged = find_read_staged(ctx, source)
    if staged is not None:
        if corpus_spec and not _in_corpus(ctx.vault, None, corpus_spec, staged_item=staged):
            raise Refusal("CORPUS_SCOPE", f"{source!r} is outside brief {target_brief.id}'s corpus")
        pub = (staged.get("processing") or {}).get("publication") or {}
        cls = staged_classification(ctx, staged)
        cand_name = str(staged.get("name") or staged["id"])
        locator = str(staged.get("clean_file") or staged.get("file") or f"staged:{staged['id']}")
        _event(ctx, {"type": "candidate", "source": cand_name, "brief": brief,
                     "staged_id": staged["id"], "acceptance_state": "unaccepted/read",
                     "classification": cls, "source_locator": locator,
                     **({"cite_as": pub["cite_as"]} if pub.get("cite_as") else {})})
        return {"candidate": cand_name, "staged_id": staged["id"],
                "acceptance_state": "unaccepted/read", "classification": cls,
                "source_locator": locator,
                **({"cite_as": pub["cite_as"]} if pub.get("cite_as") else {})}
    raise TypeError(f"no note named {source!r}")



@tool("log_use", tier="consult", effect="write", phases=("search", "judge", "find"),
      resolve={"source": "note"},
      card=Card("Record that a source was used, and for what",
                "you opened or relied on a source"))
def log_use(ctx: Context, source: str, used_for: str) -> dict:
    if IndexGateway(ctx).run(lambda engine: engine.index.note_row(source)) is not None:
        _event(ctx, {"type": "use", "source": source, "used_for": used_for})
        return {"logged": source}
    # F-B4-28: Find offers the graph tools, but a graph result is no
    # vault note, so a thread answered from a graph could not log what it used and stayed open.
    # A graph source is logged by the exact `cite_as` an outside tool returned in this
    # conversation; an invented handle is still refused.
    returned = ctx.extras.get("_outside_handles") or set()
    seen_ids = ctx.extras.get("_outside_entity_ids") or set()
    entity = re.search(r"entity:([0-9a-f]{64})", source)
    if source in returned or (entity and entity.group(1) in seen_ids and "/" in source):
        _event(ctx, {"type": "use", "source": source, "used_for": used_for, "kind": "graph"})
        return {"logged": source, "kind": "graph"}
    hint = (f" A graph result is logged by the cite_as a tool returned, e.g. {sorted(returned)[0]!r}."
            if returned else " A graph result is logged by the cite_as its tool returned.")
    raise TypeError(f"no note named {source!r}.{hint}")


# -------------------------------------------------------------------- judge

@tool("decide", tier="contribute", effect="write", phases=("judge",),
      resolve={"source": "candidate"},
      card=Card("Decide a candidate: keep (with the role it would play), context (kept as "
                "background only: it does not answer the need), reject or defer, and why. "
                "`source` may be a list: one call decides several with the same disposition "
                "and reason, e.g. rejecting a run of off-topic hits. A candidate belongs to "
                "the brief whose round found it first; name `brief` to keep it for another "
                "brief", "the Judge phase"))
def decide(ctx: Context, source: list[str],
           disposition: Literal["keep", "context", "reject", "defer"],
           reason: str, role: str = "", brief: str = "") -> dict:
    # 2026-11-20 research run: the gate wanted all 82 candidates decided, one charged call
    # each, against a Judge budget of 27. A run of off-topic hits shares one reason, so one
    # call may decide them together; a kept candidate still states its own role. `source`
    # and `reason` are required: the Lead (MiMo-V2.6-Flash) left out optional arguments
    # it needed, call after call, when only `disposition` was required.
    session = _session(ctx)
    names = [s for s in ([source] if isinstance(source, str) else list(source)) if s]
    names = list(dict.fromkeys(names))
    if not names:
        raise TypeError("name the candidate: source='...', or source=[...] for several")
    missing = [s for s in names if s not in session.candidates]
    if missing:
        raise TypeError(f"not candidates in this session: {missing[:8]}; nothing was decided")
    if disposition == "keep" and not role.strip():
        raise TypeError("a kept candidate needs its role: what would it do in this project?")
    if disposition == "keep" and len(names) > 1:
        raise TypeError("keep candidates one at a time, each with its own role; "
                        "a list in source is for context, reject or defer")
    if disposition == "context" and not (role.strip() or reason.strip()):
        raise TypeError("a context find says what background it gives (role or reason)")
    if disposition in ("reject", "defer") and not reason.strip():
        raise TypeError(f"a {disposition}ed candidate needs its reason")
    if disposition in ("keep", "context"):
        for name in names:
            candidate = session.candidates[name]
            if candidate.acceptance_state == "project_file":
                _require_project_candidate_current(ctx, candidate)
    # F-R3-7: a candidate belongs to the brief whose round found it
    # first, so three briefs over one folder all landed on B1 and B2/B3 could keep nothing:
    # their synthesis was refused "nothing was kept" with no way out. Naming the brief moves
    # the candidate there (within that brief's corpus); project evidence stays bound.
    brief = (brief or "").strip()
    moving: list[str] = []
    if brief:
        target = session.briefs.get(brief)
        if target is None:
            raise TypeError(f"unknown brief {brief!r}; briefs: {sorted(session.briefs)}")
        moving = [n for n in names if session.candidates[n].brief != brief]
        for name in moving:
            candidate = session.candidates[name]
            if candidate.acceptance_state == "project_file":
                raise Refusal("CANDIDATE_OTHER_BRIEF",
                              f"{name!r} is project evidence for brief {candidate.brief}; "
                              "add it to this brief with add_candidate")
            if target.corpus and candidate.acceptance_state == "accepted":
                row = IndexGateway(ctx).run(lambda engine, n=name: engine.index.note_row(n))
                if row is not None and not _in_corpus(ctx.vault, None, dict(target.corpus),
                                                       name=name, row=row):
                    raise Refusal("CORPUS_SCOPE", f"{name!r} is outside brief {brief}'s corpus")
    for name in names:
        _event(ctx, {"type": "decision", "source": name, "disposition": disposition,
                     "reason": reason, "role": role, **({"brief": brief} if brief else {})})
    left = [c.source for c in _session(ctx).candidates.values() if c.disposition == "undecided"]
    return {"decided": names[0] if len(names) == 1 else names, "undecided_left": len(left),
            **({"brief": brief} if brief else {}),
            **({"moved_to_brief": moving} if moving else {}),
            **({"undecided": left[:40]} if left else {})}


# --------------------------------------------------------------- synthesise

@tool("record_synthesis", tier="contribute", effect="write", phases=("synthesise",),
      card=Card("Record the synthesis for one named brief over only what survived Judge for it",
                "the Synthesise phase, before any offering",
                "outcome 'nothing' with a reason is a complete answer"))
def record_synthesis(ctx: Context, outcome: Literal["offering", "nothing"], together: str,
                     unknowns: str, open_first: str = "", cost: str = "",
                     reason: str = "", brief: str = "") -> dict:
    session = _session(ctx)
    if not brief:
        if len(session.briefs) == 1:
            brief = next(iter(session.briefs))
        elif len(session.briefs) > 1:
            raise TypeError("name the brief; each question needs its own synthesis")
    if brief and brief not in session.briefs:
        raise TypeError(f"unknown brief {brief!r}")
    kept = [c.source for c in session.candidates.values() if c.disposition == "keep"
            and (not brief or c.brief == brief)]
    if outcome == "offering" and not kept:
        elsewhere = [f"{c.source} (brief {c.brief})" for c in session.candidates.values()
                     if c.disposition == "keep" and brief and c.brief != brief]
        if elsewhere:
            raise TypeError(
                f"nothing was kept for brief {brief}; kept under other briefs: "
                f"{', '.join(elsewhere[:8])}. A candidate belongs to the brief whose round "
                f"found it first: if one answers {brief}, go back to Judge and keep it there "
                f"with decide(source=..., disposition='keep', role=..., reason=..., "
                f"brief='{brief}'); otherwise record outcome 'nothing' with the reason")
        raise TypeError("nothing was kept; record outcome 'nothing' with the reason")
    if outcome == "offering":
        for name in kept:
            candidate = session.candidates[name]
            if candidate.acceptance_state == "project_file":
                _require_project_candidate_current(ctx, candidate)
    if outcome == "nothing" and not reason.strip():
        raise TypeError("'nothing worth offering' needs its reason")
    _event(ctx, {"type": "synthesis", "outcome": outcome, "together": together,
                 "unknowns": unknowns, "open_first": open_first, "cost": cost,
                 "reason": reason, "kept": kept, "brief": brief})
    gaps = []
    if brief and session.briefs[brief].compare_projects:
        text = ("Federated cross-project search is deferred until Geo-Grapher G6. "
                "The required bounded native comparison with an explicitly selected target "
                "is a separate open capability and is not established by this synthesis.")
        _record_research_gap(ctx, brief, text, "federated_comparison")
        gaps.append(text)
    return {"recorded": outcome, "brief": brief, "kept": kept, **({"gaps": gaps} if gaps else {})}


def _record_research_gap(ctx: Context, brief: str, text: str, category: str) -> dict:
    from ..tickets import TicketStore
    ticket = TicketStore(ctx.vault).ensure(
        "partial_or_unmet", f"research:{_session(ctx).id}/{brief}/{category}",
        summary=text, evidence={"brief": brief, "category": category, "gap": text},
        opened_by="research")
    _event(ctx, {"type": "research_gap", "brief": brief, "category": category,
                 "text": text, "ticket": ticket.get("id", "")})
    return ticket


def _normal(text: str) -> str:
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"') \
        .replace("”", '"').replace("—", "-").replace("–", "-")
    text = re.sub(r"[*_`>#]", "", text)
    return " ".join(text.lower().split())


def _quote_found(ctx: Context, engine, source: str, quote: str) -> str:
    """Where the quote was found, or empty. Looks in the Source note, its
    evidence records, or (for `project:<path>`) the project's own file."""
    return _quote_source(ctx, engine, source, quote)[0]


def _page_locator(base_locator: str, full_text: str, needle: str) -> str:
    """Attach `#p.N` when `[page N]` markers identify which page contains `needle`."""
    blocks = re.split(r"(?m)^\[page\s+(\d+)\]\s*$", full_text)
    if len(blocks) >= 3:
        for idx in range(1, len(blocks) - 1, 2):
            page_no, body = blocks[idx], blocks[idx + 1]
            if needle in _normal(body):
                return f"{base_locator}#p.{page_no}"
    return base_locator


def _staged_source_units(ctx: Context, item: dict[str, Any]) -> list[tuple[str, str]]:
    """Source-passage `(locator, text)` pairs for a staged read-but-unaccepted paper.
    Reads `clean_file`, `file`, and `evidence` records only; never summary cards."""
    from .. import deep_read
    out: list[tuple[str, str]] = []
    if ctx.vault is None:
        return out
    rep, units = deep_read.source(ctx.vault, item)
    rel = str(item.get("clean_file") or item.get("file") or rep)
    for page, unit_text in units:
        if not unit_text.strip():
            continue
        loc = (f"staged:{item['id']}:{rel}#p.{page}" if page > 0
               else f"staged:{item['id']}:{rel}")
        out.append((loc, unit_text))
    if len(units) > 1:
        joined = "\n\n".join(u for _, u in units if u)
        if joined.strip():
            out.append((f"staged:{item['id']}:{rel}", joined))
    ids = {str(ref.get("id") or "") for ref in (item.get("evidence") or [])
           if isinstance(ref, dict)}
    url = str(item.get("canonical_url") or "")
    for record in EvidenceStore(ctx.vault).iter():
        if record.id in ids or (url and record.source == url):
            prose = "\n\n".join(str(v) for v in record.payload.values() if isinstance(v, str))
            if prose.strip():
                out.append((f"evidence:{record.id}", prose))
    return out


def _is_staged_card_only(item: dict[str, Any], quote: str) -> bool:
    """True when `quote` appears only in a staged item's generated summary card."""
    needle = _normal(quote)
    if not needle:
        return False
    card_parts = [str(v) for v in (item.get("sections") or {}).values() if isinstance(v, str)]
    draft = (item.get("review") or {}).get("draft") or {}
    for key in ("bottom_line", "what_it_solves"):
        if isinstance(draft.get(key), str):
            card_parts.append(draft[key])
    return needle in _normal("\n\n".join(card_parts))


def _note_source_passages(ctx: Context, engine, row: Any, fm: dict[str, Any]) -> tuple[list[tuple[str, str]], bool]:
    """Return `(passages, has_backing)` for an accepted note from its source layers."""
    passages: list[tuple[str, str]] = []
    ids = [str(i) for i in fm.get("evidence") or [] if i] if isinstance(
        fm.get("evidence"), list) else []
    store = EvidenceStore(ctx.vault)
    url = str(fm.get("canonical_url") or "")
    for record in store.iter():
        if record.id in ids or (url and record.source == url):
            prose = "\n\n".join(str(v) for v in record.payload.values() if isinstance(v, str))
            if prose.strip():
                passages.append((f"evidence:{record.id}", prose))
    for doc in engine.conn.execute("SELECT text FROM chunk WHERE note = ? AND role = "
                                   "'document'", (row["name"],)):
        if doc["text"]:
            passages.append((f"document:{row['name']}", doc["text"]))
    rel, original = _original_text(ctx, fm)
    if original:
        passages.append((f"file:{rel}", original))
    has_backing = bool(passages or fm.get("file") or fm.get("file_markdown")
                       or fm.get("kind") == "paper")
    return passages, has_backing


def _project_candidate_evidence(ctx: Context, source: str, quote: str) -> dict:
    locator, page_text = _quote_source(ctx, None, source, quote)
    if not locator:
        return {}
    session = _session(ctx)
    import os
    root = _project_root(ctx, session.project)
    root_sha256 = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf8")).hexdigest()
    relative = (root / source[len("project:"):]).resolve().relative_to(root).as_posix()
    snapshots = [event for event in _store(ctx).events(session.id)
                 if event.get("type") == "project_read_snapshot" and event.get("project") == session.project
                 and event.get("path") == relative and event.get("root_sha256") == root_sha256]
    if not snapshots:
        return {}
    last = snapshots[-1]
    page_sha256 = hashlib.sha256(page_text.encode("utf8")).hexdigest()
    pages = [event for event in _store(ctx).events(session.id)
             if event.get("type") == "project_page_returned" and event.get("project") == session.project
             and event.get("path") == relative and event.get("root_sha256") == root_sha256
             and event.get("sha256") == last["sha256"] and event.get("revision") == last["revision"]
             and event.get("page_sha256") == page_sha256 and event.get("length") == len(page_text)]
    if not pages:
        return {}
    page = pages[0]
    return {"quote": quote, "sha256": last["sha256"], "revision": last["revision"],
            "root_sha256": last["root_sha256"], "page_sha256": page_sha256,
            "offset": page["offset"], "length": page["length"]}


def _require_project_candidate_current(ctx: Context, candidate) -> None:
    expected = candidate.project_evidence
    current = _project_candidate_evidence(ctx, candidate.source, str(expected.get("quote") or "")) if expected else {}
    if not current or current != expected:
        raise Refusal("EVIDENCE_QUOTE_VERIFIED", "The project candidate no longer matches its returned source page; read and review it again")


def _quote_source(ctx: Context, engine, source: str, quote: str) -> tuple[str, str]:
    """Where the quote was found and the text it was found in, or ("", "")."""
    needle = _normal(quote)
    if source.startswith("project:"):
        from ..credentials import credential_path
        from .browse import STRUCTURAL_DOT_DIRS
        session = _session(ctx)
        root = _project_root(ctx, session.project)
        relative = source[len("project:"):]
        target = (root / relative).resolve()
        # Apply the same project-read boundary before opening a quoted file.
        if credential_path(relative) or credential_path(target) or root not in target.parents:
            return "", ""
        if any(part in STRUCTURAL_DOT_DIRS or part == "librarian-app"
               for part in target.relative_to(root).parts):
            return "", ""
        if target.is_file():
            import os
            from .. import projects
            root_sha256 = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf8")).hexdigest()
            relative = target.relative_to(root).as_posix()
            from ..session import verify_chain
            lines = jsonl_lines(_store(ctx).path(session.id).read_text(encoding="utf-8"))
            if verify_chain(lines):
                return "", ""
            records = [json.loads(line) for line in lines if line.strip()]
            receipts = [event for event in records
                        if event.get("h") and event.get("type") == "project_read_snapshot"
                        and event.get("project") == session.project and event.get("path") == relative
                        and event.get("root_sha256") == root_sha256]
            if not receipts:
                return "", ""
            before = target.stat()
            revision_before = projects.revision(root)
            raw = target.read_bytes()
            after = target.stat()
            revision_after = projects.revision(root)
            if ((before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size)
                    or revision_before != revision_after
                    or receipts[-1].get("revision") != revision_after
                    or receipts[-1].get("sha256") != hashlib.sha256(raw).hexdigest()):
                return "", ""
            text = raw.decode("utf-8", errors="replace")
            pages = [event for event in records if event.get("h") and event.get("type") == "project_page_returned"
                     and event.get("project") == session.project and event.get("path") == relative
                     and event.get("root_sha256") == root_sha256 and event.get("revision") == revision_after
                     and event.get("sha256") == receipts[-1].get("sha256")]
            for page in pages:
                start, length = page.get("offset"), page.get("length")
                if type(start) is not int or type(length) is not int or start < 0 or length <= 0:
                    continue
                excerpt = text[start:start + length]
                if (len(excerpt) == length and hashlib.sha256(excerpt.encode("utf8")).hexdigest() == page.get("page_sha256")
                        and needle in _normal(excerpt)):
                    return source, excerpt
        return "", ""
    row = engine.index.note_row(source)
    if row is None:
        staged = find_read_staged(ctx, source)
        if staged is None:
            return "", ""
        for locator, text in _staged_source_units(ctx, staged):
            if needle in _normal(text):
                return _page_locator(locator, text, needle) if "#" not in locator else locator, text
        return "", ""
    fm = json.loads(row["frontmatter"])
    passages, has_backing = _note_source_passages(ctx, engine, row, fm)
    for locator, text in passages:
        if needle in _normal(text):
            return (_page_locator(locator, text, needle) if locator.startswith("file:") else locator), text
    # W-RES-06: when a note has source backing, reject card-only quotes rather than
    # falling back to summary card sections on the note markdown.
    if has_backing:
        return "", ""
    text = (ctx.vault.root / row["path"]).read_text(encoding="utf-8", errors="replace")
    if needle in _normal(text):
        return f"note:{row['name']}", text
    return "", ""


def _original_text(ctx: Context, fm: dict) -> tuple[str, str]:
    """A Source's full original text (its conversion, else its attached file), or ("", "")."""
    from .. import text as text_mod
    rel, path = text_mod.source_original(ctx.vault, fm)
    if path is None or not path.is_file():
        return "", ""
    result = text_mod.extract(path, ctx.vault.derived / "text")
    return (rel, "\n\n".join(result.pages)) if not result.error else ("", "")


NEAREST_FLOOR = 0.4         # share of the quote's words a passage must hold to be offered


def _texts_of(ctx: Context, engine, source: str) -> list[str]:
    """Source passage texts for `source` (never summary-card-only text when backed)."""
    row = engine.index.note_row(source)
    if row is None:
        staged = find_read_staged(ctx, source)
        if staged is None:
            return []
        return [text for _, text in _staged_source_units(ctx, staged)]
    fm = json.loads(row["frontmatter"])
    passages, has_backing = _note_source_passages(ctx, engine, row, fm)
    out = [text for _, text in passages]
    if not has_backing:
        out.insert(0, (ctx.vault.root / row["path"]).read_text(encoding="utf-8", errors="replace"))
    return out


def _quote_miss(ctx: Context, engine, source: str, quote: str) -> str:
    """Why a quote was not found, with what to quote instead (M0 pass 2: a draft took eight
    tries, with nothing to correct against): the closest note names when `source` names no
    note, else the passage holding most of the quote's words, to copy word for word."""
    import difflib
    if source.startswith("project:"):
        return f"the quote was not found in {source!r}"
    row = engine.index.note_row(source)
    staged_read = find_read_staged(ctx, source) if row is None else None
    if row is None and staged_read is None:
        names = [r["name"] for r in engine.conn.execute(
            "SELECT name FROM note WHERE shape = 'source'")]
        close = difflib.get_close_matches(source, names, n=3, cutoff=0.6)
        if close:
            return (f"no catalogued note is named {source!r} - did you mean "
                    f"{', '.join(repr(c) for c in close)}?")
        # M0 pass 3: a draft cited, nine times over, a find that was staged but never
        # accepted - "names are exact" gave it nothing to correct with.
        from ..staging import StagingStore
        staged = next((i for i in StagingStore(ctx.vault).items(kind="source")
                       if str(i.get("name", "")).casefold() == source.casefold() and
                       i.get("status") != "accepted"), None)
        if staged is not None:
            return (f"{source!r} is {staged['status']} in staging, not in the library: only "
                    f"accepted sources are cited - drop the claim, or a person accepts it first")
        session = _session(ctx)
        held = sorted({str(i.get("source")) for i in session.library_items.values()
                       if i.get("status") == "accepted" and i.get("source")} |
                      {c.source for c in session.candidates.values()
                       if c.disposition in ("keep", "context")})
        return (f"no catalogued note is named {source!r}" +
                (f"; the sources this session can cite are: "
                 f"{', '.join(repr(h) for h in held[:10])}" if held else " - names are exact"))
    card_only = ""
    if staged_read is not None and _is_staged_card_only(staged_read, quote):
        card_only = (f"card-only quote rejected for {source!r}: the quote appears only on the "
                     f"summary card, not in its source passages")
    if row is not None:
        fm = json.loads(row["frontmatter"])
        _, has_backing = _note_source_passages(ctx, engine, row, fm)
        if has_backing:
            note_text = (ctx.vault.root / row["path"]).read_text(encoding="utf-8", errors="replace")
            if _normal(quote) in _normal(note_text):
                card_only = (f"card-only quote rejected for {source!r}: the quote appears only "
                             f"on the note's summary card, not in its source passages")
    words = set(re.findall(r"\w+", quote.lower()))
    best, score = "", 0.0
    for text in _texts_of(ctx, engine, source):
        # headings are structure, not the source's words: never offered as a passage
        text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", text) if x.strip()]
        for i in range(len(sentences)):
            window = ""
            for sentence in sentences[i:i + 3]:          # up to three sentences, quote-length
                window = f"{window} {sentence}".strip()
                if len(window) >= len(quote):
                    break
            got = set(re.findall(r"\w+", window.lower()))
            share = len(words & got) / max(1, len(words))
            if share > score:
                best, score = window, share
    if card_only:
        # F-B4-5: say which source passage to quote instead, so a redraft has
        # something to copy rather than a second card-only try.
        if score < NEAREST_FLOOR:
            return f"{card_only}; no source passage is close to it: quote the source's own words"
        if len(best) > 400:
            best = best[:400].rsplit(" ", 1)[0] + "..."
        return f"{card_only}; its closest source passage is \"{best}\" - quote that word for word"
    if score < NEAREST_FLOOR:
        return (f"the quote was not found in {source!r}, and no passage there is close to it: "
                f"quote the source's own words")
    if len(best) > 400:
        best = best[:400].rsplit(" ", 1)[0] + "..."
    return (f"the quote was not found in {source!r}; its closest passage is \"{best}\" - "
            f"quote it word for word, or a part of it")


def _format_classification(cls: dict[str, str]) -> str:
    parts = [f"{k}={v}" for k, v in cls.items() if v]
    return ", ".join(parts) if parts else "source_kind=paper"


def _format_claim_source(c: dict[str, Any]) -> str:
    if c.get("acceptance_state") == "verified_code_entity":
        return f"`{c['source']}` [verified code entity; locator: {c['source_locator']}]"
    if c.get("acceptance_state") == "unaccepted/read":
        cls = _format_classification(c.get("classification") or {})
        return f"`{c['source']}` [unaccepted/read; {cls}; locator: {c['source_locator']}]"
    return f"{_cite(c['source'])} ({c['found_in']})"


@tool("draft_offering", tier="contribute", effect="write", phases=("synthesise",),
      card=Card("Draft an offering with a summary and evidenced claims. Each claims item must "
                "be {text, source, quote}; source is the exact catalogued note name, or a "
                "paper graph's cite_as ('<graph-label>/doc:N'), or an exact code graph entity "
                "handle ('<graph-label>/entity:<id>'), and quote is verified against its source. "
                "In multi-brief sessions name brief= so the offering uses only that brief's synthesis. "
                "Do not use evidence_quote.",
                "the Synthesise phase, after record_synthesis",
                "Every quote is verified before anything is written; the draft is staged, "
                "not written into the vault"))
def draft_offering(ctx: Context, title: str, summary: str, claims: list[dict],
                   kind: Literal["branch_offering", "insight_report", "suggestion"] =
                   "branch_offering", brief: str = "") -> dict:
    session = _session(ctx)
    if not brief:
        if len(session.briefs) == 1:
            brief = next(iter(session.briefs))
        elif len(session.briefs) > 1:
            raise TypeError("name the brief; each report must use its own synthesis")
    synthesis = session.syntheses.get(brief) if brief else session.synthesis
    if synthesis is None and len(session.briefs) == 1:
        synthesis = session.synthesis
    if synthesis is None:
        raise TypeError("record_synthesis first: the offering is written from it")
    if not claims:
        raise TypeError("an offering makes at least one claim")
    gateway = IndexGateway(ctx)
    selected_brief = session.briefs.get(brief) if brief else None
    scoped_corpora = [selected_brief.corpus] if selected_brief and selected_brief.corpus else []
    enforce_corpus = bool(selected_brief and selected_brief.corpus)
    failures, checked = [], []
    for i, claim in enumerate(claims, 1):
        text = str(claim.get("text") or "").strip()
        source = str(claim.get("source") or "").strip()
        quote = str(claim.get("quote") or claim.get("evidence_quote") or "").strip()
        if not text or not source or not quote:
            failures.append(f"claim {i}: needs text, source and quote")
            continue
        if enforce_corpus:
            in_scope = any(_in_corpus(ctx.vault, None, c, name=source, handle=source)
                           for c in scoped_corpora)
            if not in_scope and not graph_evidence.is_code_handle(source):
                row_for_scope = gateway.run(lambda engine, s=source: engine.index.note_row(s))
                staged_for_scope = find_read_staged(ctx, source) if row_for_scope is None else None
                in_scope = any(_in_corpus(ctx.vault, None, c, name=source,
                                           row=row_for_scope, staged_item=staged_for_scope,
                                           handle=source)
                               for c in scoped_corpora)
            if not in_scope and graph_evidence.is_code_handle(source):
                graph = source.split("/entity:", 1)[0].casefold()
                in_scope = any(graph in {str(g).casefold() for g in c.get("graphs", [])}
                               for c in scoped_corpora)
            if not in_scope:
                raise Refusal("CORPUS_SCOPE", f"{source!r} is outside brief {brief}'s corpus")
        if len(quote.split()) < MIN_QUOTE_WORDS:
            failures.append(f"claim {i}: a quote of fewer than {MIN_QUOTE_WORDS} words "
                            f"proves nothing")
            continue
        cite_as = ""
        acceptance_state = "accepted"
        classification: dict[str, str] = {}
        staged_id = ""
        project_evidence: dict[str, Any] = {}
        if graph_evidence.is_code_handle(source):
            try:
                placement = graph_evidence.resolve_code_entity(ctx, source, quote)
            except Exception as exc:  # unavailable, malformed, and stale graph reads all become an explicit gap
                detail = getattr(exc, "detail", str(exc))
                gap = f"Code placement for claim {i} could not be verified: {detail}"
                _record_research_gap(ctx, brief or "session", gap, "code_placement")
                continue
            checked.append({"text": text, "source": source, "quote": quote,
                            "input_index": i - 1,
                            "found_in": placement["source_locator"],
                            "source_locator": placement["source_locator"],
                            "acceptance_state": "verified_code_entity",
                            "classification": {"source_kind": "repository_code"},
                            "code_placement": {k: placement[k] for k in (
                                "graph", "entity_id", "qualified_name", "kind", "repo_id",
                                "revision", "rel_path", "start_line", "end_line", "source_locator")},
                            "verified_text": placement["text"]})
            continue
        if is_handle(source):
            found = resolve_graph_handle(ctx, source)
            if found["note"]:
                cite_as, source = source, found["note"]
                row = gateway.run(lambda engine, s=source: engine.index.note_row(s))
                fm_row = json.loads(row["frontmatter"] or "{}") if row is not None else {}
                classification = _note_classification(ctx, row, fm_row) if row is not None else {}
                if enforce_corpus and not any(
                    _in_corpus(ctx.vault, None, c, name=source, row=row, handle=cite_as)
                    for c in scoped_corpora
                ):
                    raise Refusal("CORPUS_SCOPE", f"{cite_as} is outside the brief's corpus")
            elif found.get("staged_id"):
                cite_as = source
                source = found["staged_name"]
                acceptance_state = found["acceptance_state"]
                classification = dict(found["classification"])
                staged_id = found["staged_id"]
                staged_item = find_read_staged(ctx, staged_id)
                if enforce_corpus and not any(
                    _in_corpus(ctx.vault, None, c, staged_item=staged_item, handle=cite_as)
                    for c in scoped_corpora
                ):
                    raise Refusal("CORPUS_SCOPE", f"{cite_as} is outside the brief's corpus")
            else:
                failures.append(
                    f"claim {i}: {found['handle']} ({found['title']!r}) has no Source note in "
                    f"this library yet, so its text cannot be quoted: cite a paper that has one, "
                    f"or a person accepts it from staging first"
                )
                continue
        elif source.startswith("project:"):
            candidate = session.candidates.get(source)
            if candidate is not None and candidate.acceptance_state == "project_file":
                _require_project_candidate_current(ctx, candidate)
            # Bind the claim's own quote, which may differ from the candidate quote,
            # to the page actually returned for this source revision.
            project_evidence = _project_candidate_evidence(ctx, source, quote)
            acceptance_state = "project_file"
            classification = {"source_kind": "project_file"}
        else:
            row = gateway.run(lambda engine, s=source: engine.index.note_row(s))
            if row is not None:
                if enforce_corpus and not any(
                    _in_corpus(ctx.vault, None, c, name=source, row=row)
                    for c in scoped_corpora
                ):
                    raise Refusal("CORPUS_SCOPE", f"{source!r} is outside the brief's corpus")
                fm_row = json.loads(row["frontmatter"] or "{}")
                classification = _note_classification(ctx, row, fm_row)
                if fm_row.get("graph_paper"):
                    cite_as = str(fm_row["graph_paper"])
            else:
                staged_item = find_read_staged(ctx, source)
                if staged_item is not None:
                    if enforce_corpus and not any(
                        _in_corpus(ctx.vault, None, c, staged_item=staged_item)
                        for c in scoped_corpora
                    ):
                        raise Refusal("CORPUS_SCOPE", f"{source!r} is outside the brief's corpus")
                    source = str(staged_item.get("name") or staged_item["id"])
                    acceptance_state = "unaccepted/read"
                    classification = staged_classification(ctx, staged_item)
                    staged_id = staged_item["id"]
                    pub = (staged_item.get("processing") or {}).get("publication") or {}
                    if pub.get("cite_as"):
                        cite_as = str(pub["cite_as"])
        where = gateway.run(lambda engine, s=source, q=quote: _quote_found(ctx, engine, s, q))
        if not where:
            miss = gateway.run(lambda engine, s=source, q=quote: _quote_miss(ctx, engine, s, q))
            failures.append(f"claim {i}: {miss}")
            continue
        checked.append({
            "text": text, "source": source, "quote": quote, "input_index": i - 1, "found_in": where,
            "source_locator": where, "acceptance_state": acceptance_state,
            "classification": classification,
            **({"staged_id": staged_id} if staged_id else {}),
            **({"cite_as": cite_as} if cite_as else {}),
            **({"project_evidence": project_evidence} if project_evidence else {}),
        })
    if failures:
        raise Refusal("EVIDENCE_QUOTE_VERIFIED", "; ".join(failures))
    if not checked:
        raise Refusal("RESEARCH_GAP_ONLY", "no claims could be verified; code placement gaps were ticketed")
    review = _review_claims(ctx, gateway, checked) if _reviewing(ctx) else []
    challenges, runnable, dropped = [], [], set()
    for i, (c, verdict) in enumerate(zip(checked, review), 1):
        claim = claims[c.get("input_index", i - 1)]
        run_id = _runnable(ctx, c["text"], c["source"], verdict, "offering", session.id)
        if run_id:
            verdict["run_id"] = run_id
            runnable.append({"run_id": run_id, "claim": c["text"][:200],
                             "input": claim_run_shown(verdict["failing_input"])})
        if verdict["verdict"] == "unreadable":
            # 2026-11-20: an insight report was staged with a claim that was word salad; its
            # quote was verbatim, so only reading the claim itself could catch it. A rebuttal
            # does not keep it: the claim is rewritten.
            reason = f"claim {i} is not a readable sentence ({verdict['reason']})"
            rebuttal = ""
        elif verdict["verdict"] == "fails":
            reason = (f"claim {i}: {verdict['reason']} The passage says: "
                      f"\"{verdict['counter_quote']}\"")
            rebuttal = str(claim.get("rebuttal") or "").strip()
        else:
            reason = ""
            rebuttal = ""
        if reason:
            if rebuttal:
                c["challenge"] = {**verdict, "rebuttal": rebuttal}
                continue
            claim_key = str(claim.get("claim_id") or
                            f"{brief or 'session'}:{c.get('source', '')}:{c.get('input_index', i - 1)}")
            redrafts = int(session.claim_redrafts.get(claim_key, 0))
            if redrafts >= 2:
                gap = (f"Claim {claim_key!r} was dropped after two redrafts because the Oracle "
                       f"still challenged it: {reason}")
                _record_research_gap(ctx, brief or "session", gap, "claim_redraft_limit")
                dropped.add(i - 1)
                continue
            _event(ctx, {"type": "claim_redraft", "key": claim_key, "count": redrafts + 1})
            challenges.append(f"{reason}; redraft {redrafts + 1} of 2 remains. Rewrite the claim "
                              f"to match its evidence, or keep `claim_id={claim_key!r}` on each attempt")
            continue
    if dropped:
        checked = [c for j, c in enumerate(checked) if j not in dropped]
        review = [v for j, v in enumerate(review) if j not in dropped]
        if not checked:
            raise Refusal("RESEARCH_GAP_ONLY", "all claims were dropped after the redraft limit; gaps were ticketed")
    if review:
        _event(ctx, {"type": "review", "of": "draft_offering", "verdicts": [
            {"claim": c["text"][:200], **v} for c, v in zip(checked, review)]})
    if challenges:
        raise Refusal("REVIEW_CHALLENGED", "; ".join(challenges) + ". Revise the claim, or "
                      "keep it with claims[i].rebuttal - then the person decides",
                      {"runnable": runnable} if runnable else None)
    display_title = notes.one_line(title, "offering title")
    if not display_title or len(display_title) > 250:
        raise TypeError("an offering title must have 1 to 250 characters")
    slug = notes.device_safe(notes.safe_name(display_title) or "Offering")
    suffix = f"-{brief.lower()}" if brief else ""
    slug_id = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")[:40]
    if display_title != slug:
        title_hash = hashlib.sha256(display_title.encode()).hexdigest()[:10]
        slug_id += "-" + title_hash
        slug = f"{slug[:135].rstrip(' .')}-{title_hash}"
    offering_id = f"{session.id}-{slug_id}{suffix}"
    # D6: Unresolved / incomplete reviews or unavailable Oracle are NEVER staged as offerings.
    held_indices = [n for n, v in enumerate(review, 1) if v["verdict"] in ("unchecked", "queued")]
    if held_indices:
        from ..tickets import TicketStore
        ticket_ids: list[str] = []
        for n in held_indices:
            v = review[n - 1]
            t = TicketStore(ctx.vault).ensure(
                "held_claim", f"offering:{offering_id}/claim:{n}",
                summary=f"claim {n} held unstaged without a completed Oracle review ({v['verdict']})",
                evidence={"claim": checked[n - 1]["text"][:300],
                          "reason": v.get("reason", "")[:300],
                          "reviewer": v.get("reviewer") or {}},
                opened_by="claim-review")
            ticket_ids.append(t["id"])
        held_dir = ctx.vault.work("staging") / "held-claims"
        held_dir.mkdir(parents=True, exist_ok=True)
        held_path = held_dir / f"{offering_id}.json"
        atomic_write_text(held_path, json.dumps({
            "offering": offering_id,
            "title": display_title,
            "filename": slug,
            "session": session.id,
            "kind": kind,
            "held_claims": held_indices,
            "tickets": ticket_ids,
            "claims": checked,
            "review": review,
        }, ensure_ascii=False, indent=2))
        held_rel = held_path.relative_to(ctx.vault.root).as_posix()
        _event(ctx, {"type": "offering", "id": offering_id, "title": display_title, "filename": slug, "status": "held",
                     "path": held_rel, "brief": brief,
                     "claims": len(checked), "held_claims": held_indices})
        rev_info = (review[0].get("reviewer") or {})
        oracle_unavail = rev_info.get("status") in ("unavailable", "unassigned", "same_model")
        rule_code = "ORACLE_UNAVAILABLE" if oracle_unavail else "CLAIM_REVIEW_HELD"
        detail = (f"claim review could not run on an independent Oracle ({rev_info.get('status')}): "
                  f"offering held at {held_rel} with no Clerk fallback. "
                  "Assign an available Oracle model different from the Lead, then retry the held offering"
                  if oracle_unavail else
                  f"claim(s) {held_indices} did not complete Oracle review and are held at "
                  f"{held_rel} (tickets: {', '.join(ticket_ids)})")
        raise Refusal(rule_code, detail, {"offering": offering_id, "held_claims": held_indices,
                                          "held_path": held_rel, "tickets": ticket_ids})
    accepted_sources = sorted({c["source"] for c in checked if c.get("acceptance_state") == "accepted"})
    unaccepted_sources: list[dict[str, Any]] = []
    seen_unaccepted: set[str] = set()
    for c in checked:
        if c.get("acceptance_state") == "unaccepted/read":
            key = c.get("staged_id") or c["source"]
            if key not in seen_unaccepted:
                seen_unaccepted.add(key)
                unaccepted_sources.append({
                    "name": c["source"],
                    "staged_id": c.get("staged_id", ""),
                    "acceptance_state": c["acceptance_state"],
                    "classification": c.get("classification") or {},
                    "source_locator": c["source_locator"],
                    **({"cite_as": c["cite_as"]} if c.get("cite_as") else {}),
                })
    claim_sources = [{
        "claim": idx,
        "source": c["source"],
        "acceptance_state": c["acceptance_state"],
        "classification": c.get("classification") or {},
        "source_locator": c["source_locator"],
        **({"staged_id": c["staged_id"]} if c.get("staged_id") else {}),
        **({"cite_as": c["cite_as"]} if c.get("cite_as") else {}),
        **({"code_placement": c["code_placement"]} if c.get("code_placement") else {}),
        **({"project_evidence": c["project_evidence"]} if c.get("project_evidence") else {}),
    } for idx, c in enumerate(checked, 1)]
    session = _session(ctx)  # include any code-placement/redraft gaps recorded above
    brief_gaps = [g["text"] for g in session.research_gaps if g.get("brief") == brief]
    fm = {"type": "offering", "offering_kind": kind, "status": "draft", "title": display_title,
          "created": session.opened_at[:10], "sources": [f"[[{s}]]" for s in accepted_sources],
          "project": session.project, "attested_by": "agent", "session": session.id,
          "claim_sources": claim_sources,
          "brief": brief,
          **({"gaps": brief_gaps} if brief_gaps else {}),
          **({"unaccepted_sources": unaccepted_sources} if unaccepted_sources else {}),
          **({"cite_as": sorted({c["cite_as"] for c in checked if c.get("cite_as")})}
             if any(c.get("cite_as") for c in checked) else {})}
    # The prose is the scribe's to write, from these parts alone; the quotes
    # are set by code, verbatim, under their claims.
    written = scribe.compose(scribe.offering(display_title, summary, checked, synthesis),
                             scribe_endpoint(ctx))
    # The scribe may restate a claim after its first Oracle review. Grounding
    # alone is not semantic equivalence: only an independently supported rewrite
    # may replace the reviewed sentence. Otherwise retain the original sentence.
    rewritten = [(i, {**c, "text": written["claims"][i]})
                 for i, c in enumerate(checked)
                 if written["claims"][i] != c["text"] and not c.get("challenge")]
    rewritten_verdicts = _review_claims(ctx, gateway, [c for _, c in rewritten]) if rewritten else []
    for (i, candidate), verdict in zip(rewritten, rewritten_verdicts):
        if verdict["verdict"] == "holds":
            checked[i] = candidate
            review[i] = verdict
        else:
            written["claims"][i] = checked[i]["text"]
            written.setdefault("kept_as_given", []).append(f"claim {i + 1}: rewrite not independently supported")
    for i, c in enumerate(checked):
        if c.get("challenge"):
            written["claims"][i] = c["text"]
    if rewritten:
        _event(ctx, {"type": "review", "of": "offering_scribe_rewrites", "verdicts": [
            {"claim": c["text"][:200], **v} for (_, c), v in zip(rewritten, rewritten_verdicts)]})
    prose = written["sections"]
    from .. import research_verdict
    verdict_unreviewed = False
    if research_verdict.enabled(ctx.vault):
        parts = {"summary": prose.get("summary", summary), "together": prose.get("together", ""),
                 "unknowns": prose.get("unknowns", "")}
        excerpts = [{"source": claim["source"], "locator": claim["source_locator"],
                     "claim": claim["text"], "quote": claim["quote"],
                     "original_excerpt": claim.get("_reviewed_window", "")}
                    for claim in checked]
        verdict_read = research_verdict.review(ctx, parts, excerpts)
        _event(ctx, {"type": "review", "of": "offering_summary_verdict",
                     "brief": brief, "result": verdict_read})
        if verdict_read["verdict"] != "holds" and not verdict_read.get("incomplete"):
            raise Refusal("RESEARCH_VERDICT_HELD", verdict_read["reason"], {"review": verdict_read})
        # F-R3-10: an Oracle that gave no verdict left the brief with no way
        # forward - the refusal read as final and nothing reached the person. Such a draft
        # now stages, says on its face that its conclusion was not checked, and needs the
        # person's explicit decision to promote (as a challenged claim does).
        verdict_unreviewed = verdict_read["verdict"] != "holds"
        fm["summary_review"] = verdict_read
    claims_md = "\n\n".join(
        f"{i}. {text}\n   > {c['quote']}\n   - {_format_claim_source(c)}"
        + (f"; cite as `{c['cite_as']}`" if c.get("cite_as") else "")
        + (f"\n   - ⚑ Challenged by review: {c['challenge']['reason']} The passage says: "
           f"\"{c['challenge']['counter_quote']}\" Kept because: {c['challenge']['rebuttal']}"
           if c.get("challenge") else "")
        + (f"\n   - Failing input given: `{claim_run_shown(c['challenge']['failing_input'])}` "
           f"- not run; a person can run it (claim run `{c['challenge']['run_id']}`)"
           if c.get("challenge", {}).get("run_id") else "")
        for i, (c, text) in enumerate(zip(checked, written["claims"]), 1))
    kept = sum(1 for c in checked if c.get("challenge"))
    if review:
        fm["review"] = {"by": next((v["model"] for v in review if v["model"]), ""),
                        "reviewer": (review[0].get("reviewer") or {}).get("role", "oracle"),
                        "independence": (review[0].get("reviewer") or {}).get("status", ""),
                        **{k: sum(v["verdict"] == k for v in review)
                           for k in ("holds", "unchecked", "queued")},
                        "challenged_kept": kept}
    source_lines = [f"- [[{s}]]" for s in accepted_sources] + [
        f"- `{u['name']}` [unaccepted/read; {_format_classification(u['classification'])}; "
        f"locator: {u['source_locator']}]"
        + (f" (cite as `{u['cite_as']}`)" if u.get("cite_as") else "")
        for u in unaccepted_sources
    ]
    summary_text = prose.get("summary", summary)
    if verdict_unreviewed:
        summary_text = ("⚑ The independent check of this conclusion did not complete ("
                        + str(fm["summary_review"]["reason"])[:200]
                        + "). A person decides whether it holds.\n\n" + summary_text)
    body = notes.compose(display_title, [
        ("Summary", summary_text), ("Claims", claims_md),
        ("Together", prose.get("together", "")),
        ("Unknowns", prose.get("unknowns", "")),
        ("Open First", prose.get("open_first", "") or "Not stated."),
        ("Gaps", "\n".join(f"- {g}" for g in brief_gaps) if brief_gaps else "None stated."),
        ("Sources", "\n".join(source_lines))])
    staging = ctx.vault.work("staging") / "offerings"
    staging.mkdir(parents=True, exist_ok=True)
    path = staging / f"{offering_id}.md"
    atomic_write_text(path, notes.render(fm, body))
    from ..verification_receipts import issue as issue_review_receipt
    issue_review_receipt(ctx, path, checked, review)
    rel = path.relative_to(ctx.vault.root).as_posix()
    _event(ctx, {"type": "offering", "id": offering_id, "title": display_title, "filename": slug, "status": "staged",
                 "path": rel, "brief": brief, "claims": len(checked),
                 **({"challenged": kept} if kept else {}),
                 **({"verdict_unreviewed": True} if verdict_unreviewed else {})})
    return {"staged": rel, "offering": offering_id, "claims_verified": len(checked),
            "next": f"promote_offering(offering='{offering_id}'): a staged offering is not in "
                    f"the vault yet",
            "composed_by": written["composed_by"],
            **({"unaccepted_sources": unaccepted_sources} if unaccepted_sources else {}),
            **({"runnable": runnable} if runnable else {}),
            **({"kept_as_given": written["kept_as_given"]} if written["kept_as_given"]
               else {}),
            **({"scribe_error": written["scribe_error"]} if "scribe_error" in written
               else {})}


REVIEW_WINDOW = 2000         # characters of the source either side of a claim's quote


def _reviewing(ctx: Context) -> bool:
    """D6: Claim review on offerings is always on."""
    return True


def _review_claims(ctx: Context, gateway: IndexGateway, checked: list[dict]) -> list[dict[str, str]]:
    """One `review` task per claim: the claim, its quote and the passage the
    quote sits in - never the draft, its summary or the synthesis, so the
    draft's framing cannot lean on the verdict (Chain-of-Verification)."""
    endpoint, reviewer = _review_route(ctx)
    if endpoint is None:
        why = f"[oracle unavailable: {reviewer.get('reason') or reviewer.get('status') or 'unassigned'}]"
        return [{"verdict": "unchecked", "counter_quote": "", "reason": why,
                 "model": "", "reviewer": reviewer} for _ in checked]
    from ..verification_receipts import _digest as review_digest, _route as review_route
    bound_route = review_route(ctx)
    tasks = []
    for c in checked:
        if c.get("verified_text"):
            text = c["verified_text"]
        else:
            location, text = gateway.run(
                lambda engine, c=c: _quote_source(ctx, engine, c["source"], c["quote"]))
            if location.startswith("note:"):
                _metadata, text, _error = notes.parse(text)
        c["_reviewed_text_digest"] = review_digest(text)
        c["_reviewed_route"] = bound_route
        at = clerk.locate(c["quote"], text)
        start = max(0, at - REVIEW_WINDOW) if at >= 0 else 0
        excerpt = text[start:(at if at >= 0 else 0) + len(c["quote"]) + REVIEW_WINDOW]
        c["_reviewed_window"] = text[max(0, at - 400):max(0, at) + len(c["quote"]) + 400]
        tasks.append(clerk.review(c["text"], c["quote"], excerpt))
    out = []
    for r in clerk.run(tasks, endpoint, ctx.vault.work("queue") / "oracle"):
        verdict = r.value.get("verdict", "unchecked") if r.ok else (
            "queued" if r.status == "queued" else "unchecked")
        if verdict == "unsupported":        # the quote was found; a silent passage proves nothing
            verdict = "unchecked"
        # 2026-11-20: an insight report's reviews came back "unchecked" with no reason; the
        # reviewer's own problem (a failed schema check, a refused route) is said instead.
        why = str(r.value.get("reason", "")) if r.ok else \
            f"[review not completed: {clip_reason(r)}]"
        out.append({"verdict": verdict, "counter_quote": str(r.value.get("counter_quote", "")),
                    "reason": why, "model": r.model or "", "reviewer": reviewer,
                    **({"failing_input": r.value["failing_input"]}
                       if r.ok and r.value.get("failing_input") else {})})
    return out


def _review_route(ctx: Context) -> tuple[Any, dict[str, Any]]:
    """Who reviews the claims (M4 + D6: review kept apart from the work, no Clerk fallback).

    Requires an assigned Oracle endpoint whose resolved model differs from the Lead's.
    When the Oracle is missing, unavailable, or resolves to the Lead's model, opens an
    `oracle_unavailable` ticket and returns `(None, info)` so claims hold rather than
    falling back to the Clerk."""
    from ..oracle import independence
    from .staging import _profile_endpoint
    oracle = ctx.extras.get("oracle")
    unavailable_reason = str(ctx.extras.get("oracle_unavailable") or "")
    if oracle is None or unavailable_reason:
        if ctx.vault is not None:
            try:
                from ..tickets import TicketStore
                TicketStore(ctx.vault).ensure(
                    "oracle_unavailable", "oracle:unavailable",
                    summary="no independent Oracle is available for claim review; "
                            "no Clerk fallback permitted",
                    evidence={"status": "unavailable", "reason": unavailable_reason or "no oracle assigned"},
                    opened_by="claim-review")
            except Exception:                                # noqa: BLE001
                pass
        return None, {"role": "oracle", "status": "unavailable",
                      "reason": unavailable_reason or "no oracle assigned"}
    if ctx.vault is not None:
        check = independence(ctx.vault, "lead", "oracle")
        if check["status"] == "independent":
            return _profile_endpoint(ctx, "oracle", oracle, 3), {"role": "oracle", **check}
        try:
            from ..tickets import TicketStore
            TicketStore(ctx.vault).ensure(
                "oracle_unavailable", f"oracle:{check['status']}",
                summary=f"assigned Oracle is not independent ({check['status']}); "
                        "no Clerk fallback permitted",
                evidence=check, opened_by="claim-review")
        except Exception:                                    # noqa: BLE001
            pass
        return None, {"role": "oracle", **check}
    return None, {"role": "oracle", "status": "unavailable", "reason": "no vault"}


def clip_reason(result: Any) -> str:
    """A Clerk result's status and problem, short enough to keep on a review verdict."""
    problem = " ".join(str(getattr(result, "problems", "") or "").split())
    status = str(getattr(result, "status", "") or "")
    return f"{status}: {problem[:200]}" if problem else status or "no reply"


def _runnable(ctx: Context, claim: str, source: str, verdict: dict, origin: str,
              session: str = "") -> str:
    """A challenge's failing input, kept for a person to run - only for a claim citing a
    catalogued repository (a document's claims have no code to run)."""
    from .. import claim_run
    fi = verdict.get("failing_input")
    if not fi:
        return ""
    try:
        claim_run.repository_of(ctx.vault, source)
        return claim_run.RunnableStore(ctx.vault).add(claim, source, fi, origin, session,
                                                      verdict.get("reason", ""))
    except TypeError:
        return ""


def claim_run_shown(fi: dict) -> str:
    from ..claim_run import shown
    return shown(fi)


def _cite(source: str) -> str:
    return f"`{source}`" if source.startswith("project:") else f"[[{source}]]"


def _offering_filename(record: dict) -> str:
    return notes.device_safe(notes.safe_name(record.get("filename") or record["title"]) or "Offering")


def _promote_offering_intent(ctx: Context, kwargs: dict[str, Any]) -> WriteIntent:
    """A promotion writes the offering into Offerings/, declared before it is
    queued (CORE-05A).  It replaces no note a caller read - the destination
    must not exist - so it brings no revision.  The staged draft it removes
    is the librarian's own state under .librarian/, not a document a person
    edits, so it is no target for the document guard."""
    if not ctx.session:
        return WriteIntent(())
    session = _session(ctx)
    record = next((o for o in session.offerings if o["id"] == kwargs.get("offering")), None)
    if record is None or not record.get("path"):
        return WriteIntent(())                    # the tool refuses it in its own words
    folder = notes.safe_name(session.project or "Insights")
    return WriteIntent((f"Offerings/{folder}/{_offering_filename(record)}.md",
                        ".librarian/verification/offering-receipts.json"))


@tool("promote_offering", tier="contribute", effect="vault_write", phases=("synthesise",),
      intent=_promote_offering_intent,
      card=Card("Move a staged offering into the vault, as the vault's promotion setting "
                "allows", "the offering is drafted",
                "Under promotion.mode = 'person' this asks the person first"))
def promote_offering(ctx: Context, offering: str) -> dict:
    session = _session(ctx)
    record = next((o for o in session.offerings if o["id"] == offering), None)
    if record is not None and record.get("status") == "declined":
        raise TypeError(f"the person declined {offering!r}; it stays in Staging for them "
                        "to promote, so there is nothing to do here")
    if record is None or record.get("status") != "staged":
        raise TypeError(f"no staged offering {offering!r} in this session")
    mode = str(ctx.vault.setting("promotion", "mode") or "person")
    # A claim the review challenged and the lead model kept is for a person to
    # weigh, whatever the promotion setting; so is a conclusion the
    # Oracle could not finish checking (F-R3-10).
    if record.get("challenged") or record.get("verdict_unreviewed"):
        mode = "person"
    if mode != "agent":
        from ..verification_receipts import current_person_answer
        confirmed = session.answered("confirm", offering)
        staged_path = ctx.vault.root / record["path"]
        approved = confirmed is not None and str(confirmed["answer"]).strip().lower() in ("yes", "y", "promote")
        if confirmed is None or (approved and not current_person_answer(ctx, staged_path, confirmed)):
            if any(q["kind"] == "confirm" and q.get("ref") == offering
                   for q in session.open_questions()):
                return {"promoted": False, "waiting_for": "the person's answer"}
            from ..verification_receipts import remember_person_question, _digest as review_digest
            from ..file_access import read_bytes as read_staged_bytes
            shown_digest = review_digest(read_staged_bytes(staged_path))
            question_id = f"q{len(session.questions) + 1}"
            remember_person_question(ctx, staged_path, question_id, shown_digest)
            # F-B4-37: asked in the app, this call returns once the
            # person has answered, still "promoted": False, because it asked rather than
            # promoted. A lead read that as a failed promotion after a "yes"; say what the
            # answer needs next.
            again = {"next": f"call promote_offering(offering={offering!r}) again: that call "
                             "acts on the person's answer (yes promotes it into the vault, "
                             "anything else declines it)"}
            return {**_ask(ctx, f"Promote the offering {record['title']!r} "
                                f"({record['path']}) into the vault?", "confirm", offering,
                           ["yes", "no"], refresh=lambda: again), "promoted": False, **again}
        if str(confirmed["answer"]).strip().lower() not in ("yes", "y", "promote"):
            _event(ctx, {"type": "offering", "id": offering, "status": "declined"})
            return {"promoted": False, "declined_by_person": True}
    return {**_promote_staged(ctx, session, record, require_person_answer=mode != "agent"),
            "by": "agent setting" if mode == "agent" else "person"}


def _promote_staged(ctx: Context, session, record: dict, *, require_person_answer: bool = False) -> dict:
    """The staged draft moved into Offerings/, indexed, and checked findable (R13)."""
    offering = record["id"]
    source = ctx.vault.root / record["path"]
    if not source.is_file():
        raise TypeError(f"{record['path']} is no longer in staging")
    folder = session.project or "Insights"
    destination = ctx.vault.root / "Offerings" / notes.safe_name(folder) / f"{_offering_filename(record)}.md"
    if destination.exists():
        raise TypeError(f"{destination.relative_to(ctx.vault.root)} already exists")
    from ..verification_receipts import validate as validate_review_receipt, current_person_answer
    from ..access import person as is_person
    from ..file_access import read_bytes
    staged_bytes = read_bytes(source)
    answer = session.answered("confirm", offering)
    explicit_person = is_person(ctx) or current_person_answer(ctx, source, answer, draft_bytes=staged_bytes)
    if require_person_answer and not explicit_person:
        raise Refusal("PERSON_CONFIRMS", "The staged offering changed after the person's confirmation.")
    verified = None
    try:
        verified = validate_review_receipt(ctx, source, require_supported=not explicit_person)
    except Refusal as refusal:
        # Legacy drafts have no Core receipt. Only an actual current person
        # decision may migrate them; stale issued receipts are never ignored.
        if refusal.code != "REVIEW_RECEIPT_REQUIRED" or not explicit_person:
            raise
    if verified is not None:
        captured = verified["verified_draft_text"]
        if staged_bytes.decode("utf-8") != captured or read_bytes(source) != staged_bytes:
            raise Refusal("REVIEW_RECEIPT_STALE", "the staged offering changed after receipt validation")
        frontmatter, body, error = notes.parse(captured)
        note = notes.Note(source.stem, source, frontmatter, body, error)
    else:
        frontmatter, body, error = notes.parse(staged_bytes.decode("utf-8"))
        note = notes.Note(source.stem, source, frontmatter, body, error)
    note.frontmatter["status"] = "active"
    IndexGateway(ctx).run(lambda engine: None)
    destination.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(destination, notes.render(note.frontmatter, note.body))
    source.unlink()
    rel = destination.relative_to(ctx.vault.root).as_posix()
    with_index(ctx, lambda index: index.upsert(destination))
    _event(ctx, {"type": "offering", "id": offering, "status": "promoted", "path": rel})
    _event(ctx, {"type": "write", "tool": "promote_offering", "path": rel})
    # R13: the deliverable counts only if it exists, is indexed and search finds it by title
    findable = IndexGateway(ctx, refresh=False).run(lambda engine: any(
        result.name == destination.stem
        for result in search(engine, record["title"], "made", {}, limit=10).results))
    return {"promoted": rel, "path": rel, "findable": findable}


# ------------------------------------------- a person's view of staged offerings
# Not tools: the Staging view's Offerings tab (app.py), so a person reads a draft
# before deciding on it (Test Report A2 b), without widening the model's tool list.

def staged_offerings(vault) -> list[dict]:
    """The drafts waiting in staging/offerings/, newest first, each with its
    session's record of it and the confirm question asked about it, if open."""
    folder = vault.work("staging") / "offerings"
    if not folder.is_dir():
        return []
    sessions: dict[str, Any] = {}
    out = []
    for path in sorted(folder.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        fm = notes.load(path).frontmatter
        sid = str(fm.get("session") or "")
        if sid not in sessions:
            try:
                sessions[sid] = SessionStore(vault).load(sid) if sid else None
            except Refusal:
                sessions[sid] = None
        session = sessions[sid]
        record = next((o for o in session.offerings if o["id"] == path.stem), {}) \
            if session else {}
        asked = next((q for q in session.open_questions() if q["kind"] == "confirm"
                      and q.get("ref") == path.stem), None) if session else None
        review = fm.get("review") if isinstance(fm.get("review"), dict) else {}
        out.append({"offering": path.stem, "title": record.get("title") or path.stem,
                    "path": path.relative_to(vault.root).as_posix(),
                    "status": record.get("status", "staged"),
                    "kind": str(fm.get("offering_kind") or ""),
                    "created": str(fm.get("created") or ""),
                    "project": str(fm.get("project") or ""),
                    "claims": record.get("claims", 0), "challenged": record.get("challenged", 0),
                    "review": review, "session": sid,
                    "session_status": session.status if session else "missing",
                    "question": asked["id"] if asked else ""})
    return out


def staged_offering(vault, offering: str) -> dict:
    row = next((r for r in staged_offerings(vault) if r["offering"] == offering), None)
    if row is None:
        raise TypeError(f"no staged offering {offering!r}")
    return {**row, "text": (vault.root / row["path"]).read_text(encoding="utf-8")}


def decide_offering(ctx: Context, offering: str, decision: str) -> dict:
    """A person promotes or declines a staged draft from the Staging view.

    An open confirm question about it is answered first, recording the decision
    and waking the session's call that waits on it, if one does; that call then
    carries it out. Otherwise it is carried out here, recorded in the draft's own
    session log. A person's decision is not held to the phase the agent's session
    has reached: a draft left staged when its session closed can still be promoted."""
    from ..access import person as is_person
    if not is_person(ctx):
        raise Refusal("PERSON_CONFIRMS", "the staged offering decision must come from the person")
    if decision not in ("promote", "decline"):
        raise TypeError("decision is 'promote' or 'decline'")
    row = next((r for r in staged_offerings(ctx.vault) if r["offering"] == offering), None)
    if row is None:
        raise TypeError(f"no staged offering {offering!r}")
    if row["session_status"] == "missing":
        raise TypeError(f"{row['path']}: the session that drafted it has no log here")
    ctx = Context(tier=ctx.tier, vault=ctx.vault, session=row["session"], extras=ctx.extras)
    if row["question"]:
        out = answer(ctx, row["question"], "yes" if decision == "promote" else "no")
        if out["resumed"]:
            return {"answered": row["question"], "decision": decision, "resumed": True}
    session = _session(ctx)
    record = next((o for o in session.offerings if o["id"] == offering), None)
    if record is None:
        raise TypeError(f"the session {row['session']} has no record of {offering!r}")
    if decision == "decline":
        if record.get("status") != "declined":
            _event(ctx, {"type": "offering", "id": offering, "status": "declined",
                         "by": "person"})
        return {"declined": offering, "path": row["path"]}
    return {**_promote_staged(ctx, session, record), "by": "person"}


# ----------------------------------------------------------------- check out

@tool("record_application", tier="consult", effect="vault_write", phases=("check_out",),
      resolve={"sources_used": "note"},
      card=Card("Record what was applied, where, what it replaced, and what the library "
                "should learn", "checking out of an apply session",
                "Use sources_used for catalogued notes and graph_sources for same-session code citations "
                "with exact handle and quote. Anything used or wanted that the "
                "library does not hold goes in `unresolved_sources` (a URL, owner/repo, DOI "
                "or arXiv id is queued for intake; a bare name is recorded as a gap)"))
def record_application(ctx: Context, title: str, stage: str, outcome: str,
                       sources_used: list[str], needed: str, found_and_taken: str,
                       replaced: str, should_learn: str,
                       unresolved_sources: list[str] | None = None,
                       project_files: list[str] | None = None,
                       changes: list[dict] | None = None,
                       graph_sources: list[dict] | None = None) -> dict:
    session = _session(ctx)
    if len(graph_sources or []) > 20:
        raise TypeError("An application accepts at most 20 graph citations")
    graph_refs = []
    for citation in graph_sources or []:
        if not isinstance(citation, dict):
            raise TypeError("Each graph source must be an object with handle and quote")
        handle = citation.get("handle")
        quote = citation.get("quote")
        if not isinstance(handle, str) or not isinstance(quote, str) or len(quote) > 4000:
            raise TypeError("Each graph source needs a handle and a quote of at most 4000 characters")
        graph_refs.append(graph_evidence.verify_observed_code_source(ctx, handle, quote))
    unresolved = [str(u).strip() for u in unresolved_sources or [] if str(u).strip()]
    unknown = IndexGateway(ctx).run(lambda engine: [s for s in sources_used if engine.index.note_row(s) is None])
    if unknown:
        raise Refusal("APPLICATION_SOURCE_UNKNOWN",
                      f"not catalogued notes: {unknown}; a source the library does not hold goes in "
                      f"unresolved_sources, never in sources_used")
    if not sources_used and not graph_refs:
        # A named refusal, not a TypeError: the external project is told what to do.
        raise Refusal("APPLICATION_SOURCES_REQUIRED",
                      "if the library held nothing used, update_plan(no_application=reason) and "
                      "queue_source the leads")
    name = notes.safe_name(title if title.startswith("Application - ")
                           else f"Application - {title}")
    path = ctx.vault.root / "Applications" / f"{name}.md"
    if path.exists():
        raise TypeError(f"Applications/{name}.md already exists")
    from ..access import application_provenance
    from ..coordination import fingerprint
    # Each cited source pinned to the revision that was used (M2): a later reader can
    # tell whether the note it cites still says what the project took from it.
    located = IndexGateway(ctx).run(lambda engine: [(s, engine.index.note_row(s)["path"]) for s in sources_used])
    source_refs = [{"note": s, "path": rel, "revision": fingerprint(ctx.vault.root / rel)}
                   for s, rel in located]
    fm = {**application_provenance(ctx), "type": "application", "project": session.project or session.question,
          "stage": stage, "outcome": outcome, "sources_used": [f"[[{s}]]" for s in sources_used],
          "source_refs": source_refs,
          **({"graph_source_refs": graph_refs} if graph_refs else {}),
          "attested_by": "agent", "session": session.id,
          **({"unresolved_sources": unresolved} if unresolved else {})}
    # An uncatalogued lead is recorded as one, never as a source,
    # and a fetchable one goes to the intake queue with this application as its reason.
    leads = []
    for ref in unresolved:
        try:
            _intake.capture(ref, ctx.vault)
        except ValueError:
            leads.append({"ref": ref, "status": "recorded: no fetchable reference"})
            continue
        queued = _intake.enqueue(ctx.vault, ref, f"named in {name}", session.id,
                                 session=session.id)
        leads.append({"ref": ref, "status": "queued for intake", "id": queued["id"]})
    sections = [("What Was Needed", needed), ("What Was Found And Taken", found_and_taken),
                ("What It Replaced", replaced), ("What The Catalogue Should Learn", should_learn)]
    if leads:
        sections.append(("Not Yet In The Library", "\n".join(
            f"- {lead['ref']} ({lead['status']})" for lead in leads)))
    if graph_refs:
        sections.append(("Repository Evidence", "\n".join(
            f"- `{ref['handle']}` at `{ref['source_locator']}`" for ref in graph_refs)))
    # Project work kept apart - files inspected or changed, and
    # changes proposed versus applied, each with its outcome
    files = [str(f).strip() for f in project_files or [] if str(f).strip()]
    if files:
        sections.append(("Project Files", "\n".join(f"- `{f}`" for f in files[:60])))
    rows = []
    for c in changes or []:
        status = str(c.get("status") or "")
        if status not in ("proposed", "applied") or not str(c.get("change") or "").strip():
            raise TypeError("each change is {change, status: proposed|applied, outcome}")
        rows.append(f"- **{status}**: {c['change']}" +
                    (f" - outcome: {c['outcome']}" if c.get("outcome") else ""))
    if rows:
        sections.append(("Changes", "\n".join(rows)))
    body = notes.compose(name, sections)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, notes.render(fm, body))
    with_index(ctx, lambda index: index.upsert(path))
    rel = path.relative_to(ctx.vault.root).as_posix()
    _event(ctx, {"type": "write", "tool": "record_application", "path": rel})
    linked = _link_project_application(ctx, session, rel, name)
    return {"recorded": rel, "path": rel, **({"unresolved": leads} if leads else {}),
            **({"project_reference": linked} if linked else {})}


@tool('clear_session_taint', tier='curate', effect='write', scope='session',
      card=Card('Person review of the exact source set before clearing session publication taint'))
def clear_session_taint(ctx: Context, checkpoint_id: str = '') -> dict:
    from ..access import clear_taint, person
    from ..checkpoints import CheckpointStore
    if not person(ctx):
        raise Refusal('PERMISSION_DENIED', 'Only a person may review/clear publication provenance')
    if checkpoint_id:
        return clear_taint(ctx, checkpoint_id)
    sources = _store(ctx).load(ctx.session).review_sources
    checkpoint = CheckpointStore(ctx.vault).create('publication_taint', ctx.session,
        evidence={'session': ctx.session, 'sources': sources},
        choices=['decline', 'approve'], default='decline', requester='person')
    return {'checkpoint': checkpoint, 'taint_sources': sources}


def _link_project_application(ctx: Context, session, rel: str, name: str) -> str:
    """A project-side pointer to the canonical Application (one record, in the vault),
    when the session's project has an allowed folder."""
    import json as _json
    from .. import projects
    try:
        root = _project_root(ctx, session.project)
    except (Refusal, TypeError):
        return ""
    target = projects.sidecar(ctx.vault, root) / 'applications' / f'{notes.safe_name(name)}.json'
    if not target.parent.is_dir():
        return ""
    target.write_text(_json.dumps({"application": rel, "library": ctx.vault.root.name,
                                   "session": session.id}, indent=1), encoding="utf-8")
    projects.log(root, {"event": "application recorded", "application": rel}, vault=ctx.vault)
    return target.relative_to(root).as_posix() if target.is_relative_to(root) else str(target)


# --------------------------------------------------------------- W3 · weekly-review

_RELATIVE_SINCE = re.compile(r"^-(\d+)([dw])$")


def _since_cutoff(since: str) -> str:
    """A UTC ISO timestamp, comparable with every event's own `t`. Anything
    that is not an offset or a real date/time is refused: comparing a stray
    string against timestamps silently matched everything before."""
    since = since.strip()
    match = _RELATIVE_SINCE.match(since)
    if match:
        days = int(match.group(1)) * (7 if match.group(2) == "w" else 1)
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        return cutoff.isoformat(timespec="seconds")
    try:
        if len(since) == 10:                     # a date: the start of that day, locally
            moment = datetime.combine(date.fromisoformat(since), datetime.min.time()).astimezone()
        else:
            moment = datetime.fromisoformat(since)
            if moment.tzinfo is None:
                moment = moment.astimezone()
    except ValueError:
        raise TypeError(f"since is an offset ('-7d', '-2w') or an ISO date/time, not "
                        f"{since!r}") from None
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


@tool("activity", tier="consult", effect="read",
      returns=("since", "uses", "writes"),
      card=Card("What was read and written across every session, since a cutoff",
                "a weekly review, or catching up on cross-session work",
                "`since` accepts a relative offset ('-7d') or an ISO date/time. Unlike a "
                "single session's own uses/writes, this crosses every session in the vault"))
def activity(ctx: Context, since: str = "-7d", project: str = "") -> dict:
    cutoff = _since_cutoff(since)
    store = _store(ctx)
    uses: list[dict] = []
    writes: list[dict] = []
    for row in store.list():
        if project and row["project"] != project:
            continue                      # a pursuit's review reads only its own threads
        session = store.load(row["id"])
        for u in session.uses:
            if u.get("t", "") >= cutoff:
                uses.append({"session": session.id, "project": session.project, **u})
        for w in session.writes:
            if w.get("t", "") >= cutoff:
                writes.append({"session": session.id, "project": session.project, **w})
    uses.sort(key=lambda e: e.get("t", ""))
    writes.sort(key=lambda e: e.get("t", ""))
    return {"since": cutoff, "uses": uses, "writes": writes}


@tool("reflection_draft", tier="contribute", effect="write", scope="session",
      returns=("project", "gathered", "draft", "ok", "status", "reason"),
      card=Card("Draft a short reflection from a week's own gathered tasks, activity and desk",
                "a weekly review, once agenda/activity/desk_show have been gathered",
                "Grounded only in what is passed in - gathered facts, never source evidence - "
                "and never written to the vault by this tool: reflection_accept does that, "
                "after a person has read it"))
def reflection_draft(ctx: Context, project: str, agenda_buckets: dict, activity_summary: dict,
                     desk: dict | None = None) -> dict:
    lines = ["Tasks:"]
    buckets = agenda_buckets or {}
    for bucket in ("overdue", "today", "this_week"):
        for item in buckets.get(bucket, [])[:10]:
            lines.append(f"- [{bucket}] {item.get('text', '')} ({item.get('note', '')})")
    # Later and undated tasks were dropped, so a week of undated tasks read as none
    # (2026-11-19, workflow review): a few of each, and how many there are.
    for bucket in ("later", "undated"):
        rows = buckets.get(bucket, [])
        for item in rows[:5]:
            lines.append(f"- [{bucket}] {item.get('text', '')} ({item.get('note', '')})")
        if len(rows) > 5:
            lines.append(f"- and {len(rows) - 5} more {bucket} tasks")
    lines.append("Activity:")
    for u in (activity_summary or {}).get("uses", [])[:15]:
        lines.append(f"- used {u.get('source', '')} for {u.get('used_for', '')}")
    for w in (activity_summary or {}).get("writes", [])[:15]:
        lines.append(f"- wrote via {w.get('tool', '')} "
                     f"({w.get('path') or w.get('concept') or ''})")
    titles = [row.get("note", "") for row in (desk or {}).get("working_set", [])]
    if titles:
        lines.append("On the desk: " + ", ".join(titles))
    gathered = "\n".join(lines)
    drafted = clerk.run([clerk.reflection(gathered)], clerk_endpoint(ctx),
                        ctx.vault.work("queue") / "clerk")[0]
    text = str(drafted.value.get("reflection", "")).strip() if drafted.ok else ""
    out = {"project": project, "gathered": gathered, "draft": text, "ok": drafted.ok,
           "status": drafted.status, "drafted_by": drafted.model if drafted.ok else "",
           "reason": ""}
    if not drafted.ok:
        # An empty draft says why (a queued task, a refusal, an unqualified route), instead
        # of finishing silently with draft "" and ok false.
        out["reason"] = (drafted.problems or f"the Clerk's draft is {drafted.status}")[:400]
    return out


@tool("reflection_accept", tier="curate", effect="vault_write", scope="library",
      returns=("project", "recorded"),
      card=Card("Append a reflection to a pursuit's own Reflections section",
                "a person has read a drafted (or their own) reflection and wants it kept",
                "Person-only: a reflection is never written to the vault except by a "
                "person's own decision, whatever it was drafted from"))
def reflection_accept(ctx: Context, project: str, text: str) -> dict:
    if not text.strip():
        raise TypeError("a reflection needs text")
    row = IndexGateway(ctx).run(lambda engine: engine.index.note_row(project, shape="project"))
    if row is None or row["shape"] != "project":
        raise TypeError(f"no pursuit named {project!r}; create_project first")
    path = ctx.vault.root / row["path"]
    loaded = notes.load(path)
    entry = f"- {date.today().isoformat()}: {notes.one_line(text, 'a reflection')}"
    body = notes.append_to_section(loaded.body, "Reflections", entry)
    atomic_write_text(path, notes.render(loaded.frontmatter, body))
    with_index(ctx, lambda index: index.upsert(path))
    return {"project": row["name"], "recorded": entry}


@tool("task_route", tier="curate", effect="vault_write", scope="library",
      returns=("note", "task", "action"),
      card=Card("Triage one overdue task: reschedule it, drop it, or keep it as is",
                "a weekly review's overdue list - decided by the person, never the model",
                "Person-only: overdue triage is a person's call at review time"))
def task_route(ctx: Context, note: str, text: str,
              action: Literal["reschedule", "drop", "keep"], new_due: str = "") -> dict:
    row = IndexGateway(ctx).run(lambda engine: engine.index.note_row(note))
    if row is None:
        raise TypeError(f"no note named {note!r}; names are exact, including owner prefixes")
    if action == "keep":
        return {"note": row["name"], "task": text, "action": "keep"}
    path = ctx.vault.root / row["path"]
    loaded = notes.load(path)
    task = _agenda.find_open(loaded.body, text)
    if task is None:
        raise TypeError(f"no open task {text!r} on {note!r}")
    if action == "drop":
        # The whole line goes, with its own line ending (LF or CRLF alike).
        newline = loaded.body.find("\n", task.end)
        body = (loaded.body[:task.start] + loaded.body[newline + 1:] if newline != -1
                else loaded.body[:task.start].rstrip("\r\n") + "\n")
    else:
        if not new_due or not DUE_DATE.match(new_due):
            raise TypeError("reschedule needs new_due (YYYY-MM-DD)")
        # Only the date changes: indentation, status and any other Tasks
        # signifiers (priority, recurrence) stay exactly as the person wrote them.
        line = (_agenda.DUE.sub(f"📅 {new_due}", task.line, count=1)
                if _agenda.DUE.search(task.line) else f"{task.line} 📅 {new_due}")
        body = loaded.body[:task.start] + line + loaded.body[task.end:]
    atomic_write_text(path, notes.render(loaded.frontmatter, body))
    with_index(ctx, lambda index: index.upsert(path))
    return {"note": row["name"], "task": text, "action": action}
