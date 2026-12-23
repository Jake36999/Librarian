"""Track E Sprint E2 tests: W-RES-01, W-RES-02, W-RES-05, W-CIT-02, W-RES-06, D6, and B3 seam."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from resource_librarian import clerk, graph_evidence, notes, tools  # noqa: F401
from resource_librarian.conversions import ConversionStore
from resource_librarian.registry import REGISTRY, Card, Context, ToolSpec
from resource_librarian.session import (Brief, Session, SessionStore, _gate_synthesise,
                                        after_call, before_call)
from resource_librarian.staging import StagingStore
from resource_librarian.tickets import TicketStore
from resource_librarian.vault import render_config
from resource_librarian.rules import Refusal

from conftest import add_source, pdf_bytes
from test_sessions import OSQUERY_LINE, Model, enable_oracle, library  # noqa: F401


def test_synthesis_state_is_per_brief_and_gate_lists_each_unfinished_report():
    s = Session("s1", "explore")
    s.briefs = {"B1": Brief("B1", "first question", ["GPU"]),
                "B2": Brief("B2", "second question", ["GPU"])}
    s.apply({"type": "synthesis", "brief": "B1", "outcome": "offering", "kept": ["a"]})
    s.apply({"type": "synthesis", "brief": "B2", "outcome": "nothing", "kept": [],
             "reason": "no evidence"})
    assert s.syntheses["B1"]["outcome"] == "offering"
    assert s.syntheses["B2"]["outcome"] == "nothing"
    missing = _gate_synthesise(s, None)
    assert any("draft_offering(brief='B1')" in item for item in missing)
    assert not any("B2" in item for item in missing)


def test_code_entity_placement_requires_exact_graph_entity_and_source_quote(monkeypatch):
    graph_label = "Project-Code"
    entity_id = "entity:" + "a" * 64
    source = "def answer():\n    return 'verified source text for the placement'\n"
    payload = {"entities": [{"entity_id": entity_id, "qualified_name": "pkg.answer",
                              "kind": "function"}],
               "chunks": [{"text": source,
                           "source": {"repo_id": "repo-1", "revision": "abc123",
                                      "rel_path": "src/pkg.py", "start_line": 4,
                                      "end_line": 5}}]}
    name = graph_evidence.GET_ENTITY_CONTENT
    REGISTRY.register(ToolSpec(name=name,
        fn=lambda ctx, graph_id, entity_id: {"structuredContent": payload},
        tier="contribute", effect="read", card=Card("code", "test"),
        needs_vault=False, external=True, schema={"type": "object", "properties": {}}))
    monkeypatch.setattr(graph_evidence, "graph_labels", lambda vault: [graph_label])
    try:
        found = graph_evidence.resolve_code_entity(
            SimpleNamespace(vault=object()), f"{graph_label}/{entity_id}",
            "verified source text for the placement")
        assert found["qualified_name"] == "pkg.answer"
        assert found["source_locator"] == "repo-1/src/pkg.py@abc123:4-5"
        with pytest.raises(Refusal, match="CODE_ENTITY_UNVERIFIED"):
            graph_evidence.resolve_code_entity(SimpleNamespace(vault=object()),
                f"{graph_label}/{entity_id}", "fabricated passage not found in source")
        payload["chunks"][0]["source"]["revision"] = ""
        with pytest.raises(Refusal, match="revisioned repository line locator"):
            graph_evidence.resolve_code_entity(SimpleNamespace(vault=object()),
                f"{graph_label}/{entity_id}", "verified source text for the placement")
        with pytest.raises(Refusal, match="CODE_GRAPH_UNAVAILABLE"):
            graph_evidence.resolve_code_entity(SimpleNamespace(vault=object()),
                "Other-Project/" + entity_id, "verified source text for the placement")
    finally:
        REGISTRY.unregister(name)


def _walk_to_need(m: Model, *, purpose: str = "explore", question: str = "research brief",
                  topics: list[str] | None = None) -> None:
    m.ok("open_session", purpose=purpose, question=question)
    if topics is not None:
        m.ok("update_plan", fields={"topics": topics})
    m.ok("advance")  # frame -> map
    m.ok("update_plan", fields={"map": "mapped vault"})
    m.ok("advance")  # map -> need


def _stage_read_paper(vault, *, item_id: str = "paper-sparse", name: str = "Sparse Attention Paper",
                      rel_pdf: str = "Inbox/papers/sparse.pdf",
                      pages: list[str] | None = None,
                      card_summary: str = "Summary card paraphrase about memory gains.",
                      cite_as: str = "Lib-third-party-papers/doc:12",
                      graph_id: str = "Lib-third-party-papers",
                      purpose: str = "third-party", stratum: str = "third_party",
                      status: str = "enriched") -> dict:
    pdf_path = vault.root / rel_pdf
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    page_texts = pages or [
        "Introduction to sparse attention kernels on CPU.",
        "Sparse attention reduces memory overhead across long context windows.",
    ]
    pdf_path.write_bytes(pdf_bytes([[p] for p in page_texts]))
    conv_store = ConversionStore(vault)
    req = conv_store.request(pdf_path, "text-layer:v1")
    # Ensure explicit third-party authorship if no folder decision exists yet.
    from resource_librarian import content_roots
    manifest = content_roots.load(vault.root) or {"version": 1, "roots": [{"path": ".", "access": "read_write"}], "excludes": []}
    manifest["roots"].append({"path": "Inbox/papers", "access": "read_only", "authorship": stratum})
    content_roots._write_json(content_roots.manifest_path(vault.root), manifest)
    req = conv_store.request(pdf_path, "text-layer:v1")
    markdown = "\n\n".join(f"[page {n}]\n{txt}" for n, txt in enumerate(page_texts, 1))
    saved = conv_store.save(req, markdown, pages=len(page_texts),
                            needed=len(page_texts), read=len(page_texts))
    item = {
        "id": item_id,
        "kind": "source",
        "source_kind": "paper",
        "status": status,
        "name": name,
        "title": name,
        "file": rel_pdf,
        "clean_file": saved["path"],
        "purpose": purpose,
        "stratum": stratum,
        "authorship": stratum,
        "sections": {"Bottom Line": card_summary, "What It Solves": card_summary},
        "review": {"draft": {"status": "ok", "bottom_line": card_summary,
                             "what_it_solves": card_summary}},
        "processing": {
            "coverage": "full",
            "stages": {"read": {"status": "complete"}},
            "publication": {
                "graph_id": graph_id,
                "document_id": cite_as.split("/", 1)[1] if "/" in cite_as else "doc:12",
                "cite_as": cite_as,
                "status": "complete",
            },
        },
        "history": [],
    }
    StagingStore(vault).add(item)
    return item


# ----------------------------------------------------------------- W-RES-01

def test_corpus_only_candidates_and_out_of_corpus_blocked(library):
    add_source(library.root, "Corpus Paper", "Sparse kernel state indexing in SQL.",
               kind_folder="papers")
    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    _walk_to_need(m, question="host state indexing")
    opened = m.ok("open_brief", need="quasar spectral kernel observability",
                  disqualifiers=["requires a GPU"],
                  corpus={"sources": ["osquery"], "folders": ["Sources/papers"]})
    assert set(opened["already_held"]) <= {"osquery", "Corpus Paper"}
    assert "duckdb" not in opened["already_held"]

    m.ok("advance")  # need -> search
    rnd = m.ok("research_round", queries=["SQL database", "kernel", "pictures of cats"],
               brief="B1")
    assert set(rnd["new_candidates"]) <= {"osquery", "Corpus Paper"}
    assert "painter" not in rnd["new_candidates"]
    assert "duckdb" not in rnd["new_candidates"]
    assert "painter" in rnd.get("excluded_out_of_corpus", [])

    # outside=True is disallowed when brief defines a corpus scope.
    outside_err = m("research_round", queries=["SQL"], brief="B1", outside=True)
    assert outside_err["error"] == "invalid_arguments"

    m.ok("checkpoint", learned="corpus hits checked", subthreads=["osquery", "Corpus Paper"],
         next_targets=["osquery"])
    m.ok("checkpoint", learned="no new finds", subthreads=["osquery", "Corpus Paper"],
         next_targets=["osquery"]) if not m.ok("session_status")["open_items"] else None
    # Force stopping rule with identical round if needed.
    if m.ok("session_status")["open_items"]:
        m.ok("research_round", queries=["SQL database"], brief="B1")
        m.ok("checkpoint", learned="done", subthreads=["osquery", "Corpus Paper"],
             next_targets=["osquery"])
    m.ok("advance")  # search -> judge

    bad_add = m("add_candidate", source="painter", brief="B1")
    assert bad_add["refused"] == "CORPUS_SCOPE"
    assert "painter" not in SessionStore(library).load(m.ctx.session).candidates

    m.decide_all(keep={"osquery"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")  # judge -> synthesise
    m.ok("record_synthesis", outcome="offering", together="osquery fits corpus",
         unknowns="none", open_first="osquery")

    bad_draft = m("draft_offering", title="Leak Check", summary="s", claims=[
        {"text": "painter draws pictures of cats", "source": "painter",
         "quote": "Draws pictures of cats."}])
    assert bad_draft["refused"] == "CORPUS_SCOPE"


# ----------------------------------------------------------------- W-RES-02

def test_five_question_brief_manifest_budget_completes_without_extension(library):
    topics = ["q1", "q2", "q3", "q4", "q5"]
    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    _walk_to_need(m, question="five-part host study", topics=topics)
    for idx, t in enumerate(topics, 1):
        out = m.ok("open_brief", need=f"operating system state {t}",
                   disqualifiers=["requires a GPU"], topic=t)
        assert out["manifest_budget"]["brief_count"] == 5
    m.ok("advance")  # need -> search
    search_budget_1 = m.ok("session_status")["budget_left"]
    m.ok("research_round", queries=["operating system state"], brief="B1")
    m.ok("checkpoint", learned="round 1", subthreads=["tables", "events"],
         next_targets=["osquery"])
    m.ok("research_round", queries=["operating system state"], brief="B1")
    m.ok("checkpoint", learned="stopped", subthreads=["tables", "events"],
         next_targets=["osquery"])
    m.ok("advance")  # search -> judge

    # Revisit search and then back to judge and synthesise: budget must NOT halve!
    m.ok("advance", target="search", reason="second look")
    search_budget_2 = m.ok("session_status")["budget_left"]
    assert search_budget_2 >= search_budget_1 - 5  # NOT halved (was 88 -> 44 before)
    m.ok("advance")  # search -> judge
    m.decide_all(keep={"osquery"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")  # judge -> synthesise
    synth_full = m.ok("session_status")["budget_left"]
    assert synth_full >= 40
    m.ok("advance", target="judge", reason="check candidate")
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")  # back to synthesise
    synth_revisit = m.ok("session_status")["budget_left"]
    assert synth_revisit == synth_full  # navigation calls do not consume model-call budget

    m.ok("record_synthesis", outcome="offering", together="osquery answers",
         unknowns="none", open_first="osquery", brief="B1")
    for b in ("B2", "B3", "B4", "B5"):
        m.ok("record_synthesis", outcome="nothing", together="", unknowns="",
             reason="no separate evidence was kept for this question", brief=b)
    staged = m.ok("draft_offering", title="Five Brief Synthesis", summary="Start with osquery.",
                  brief="B1", claims=[{"text": "osquery exposes OS state as SQL", "source": "osquery",
                           "quote": OSQUERY_LINE}])
    asked = m.ok("promote_offering", offering=staged["offering"])
    m.person(asked["question_id"], "yes")
    m.ok("promote_offering", offering=staged["offering"])
    m.ok("advance")  # synthesise -> check_out
    m.ok("close_brief", brief="B1", coverage="covered", note="osquery")
    for b in ("B2", "B3", "B4", "B5"):
        m.ok("close_brief", brief=b, coverage="partial", note="shared osquery finding")
    closed = m.ok("close_session", summary="Five-question brief completed", gaps="B2-B5 partial")
    assert closed["completion"]["complete"]
    assert SessionStore(library).load(m.ctx.session).extended == {}


def test_manifest_envelope_ships_in_report_mode_first_then_refuses_when_enabled(library):
    m = Model(library)
    _walk_to_need(m, question="budget report check")
    m.ok("open_brief", need="operating system state", disqualifiers=["GPU"])
    SessionStore(library).append(m.ctx.session, {"type": "research_manifest", "manifest": {
        "total_envelope": 1, "phase_budgets": {"need": 50}, "enforce": "report",
        "brief_count": 1, "digest": "test-report"}})
    # Exercise the same call recorder used by the registry at the exact threshold.
    after_call("search", {"query": "osquery"}, {}, m.ctx, effect="read")
    report = SessionStore(library).load(m.ctx.session)
    assert report.research_envelope_status()["envelope_exceeded"]
    assert report.budget_reports[-1]["mode"] == "report"

    SessionStore(library).append(m.ctx.session, {"type": "research_manifest", "manifest": {
        "total_envelope": 1, "phase_budgets": {"need": 50}, "enforce": "refuse",
        "brief_count": 1, "digest": "test-refuse"}})
    with pytest.raises(Refusal, match="BUDGET_SPENT"):
        before_call("search", "read", m.ctx)


# ------------------------------------------------ W-RES-05 / W-CIT-02 / W-RES-06

def test_read_unaccepted_paper_eligible_in_corpus_and_distinguishable_in_offering(library):
    _stage_read_paper(library)
    # Also stage an UNREAD paper in the same folder: it must NOT become eligible.
    StagingStore(library).add({
        "id": "paper-unread", "kind": "source", "source_kind": "paper", "status": "staged",
        "name": "Unread Paper", "title": "Unread Paper", "file": "Inbox/papers/unread.pdf",
        "history": [],
    })

    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    _walk_to_need(m, question="sparse context memory")
    opened = m.ok("open_brief", need="sparse attention memory overhead",
                  disqualifiers=["requires a GPU"],
                  corpus={"folders": ["Inbox/papers"], "sources": ["osquery"]})
    assert "Sparse Attention Paper" in opened["already_held"]
    assert "Unread Paper" not in opened["already_held"]

    m.ok("advance")  # need -> search
    rnd = m.ok("research_round", queries=["sparse attention memory"], brief="B1")
    assert "Sparse Attention Paper" in rnd["new_candidates"]
    assert "Unread Paper" not in rnd["new_candidates"]
    m.ok("checkpoint", learned="found read-unaccepted paper", subthreads=["sparse", "osquery"],
         next_targets=["sparse"])
    m.ok("research_round", queries=["sparse attention memory"], brief="B1")
    m.ok("checkpoint", learned="stopped", subthreads=["sparse", "osquery"], next_targets=["sparse"])
    m.ok("advance")  # search -> judge

    # Also test graph handle resolution for read-but-unaccepted paper (W-CIT-02).
    def get_document(ctx, graph_id, request):
        res = ({"id": "doc:12", "title": "Sparse Attention Paper", "provenance": "third_party"}
               if request.get("title") == "doc:12" else {"error": {"code": "NOT_FOUND"}})
        return {"server": "geo-grapher", "untrusted": True, "is_error": False,
                "content": json.dumps({"graph_label": graph_id, "result": res})}

    REGISTRY.register(ToolSpec(name=graph_evidence.GET_DOCUMENT, fn=get_document, tier="contribute",
                               effect="read", card=Card("paper", "test"), needs_vault=False,
                               external=True, schema={"type": "object", "properties": {}}))
    try:
        added = m.ok("add_candidate", source="Lib-third-party-papers/doc:12", brief="B1")
        assert added["staged_id"] == "paper-sparse"
        assert added["acceptance_state"] == "unaccepted/read"
        assert "warning" not in added
        m.decide_all(keep={"Sparse Attention Paper", "osquery"})
        m.ok("record_assumptions", assumptions=[])
        m.ok("advance")  # judge -> synthesise
        m.ok("record_synthesis", outcome="offering",
             together="Sparse Attention Paper and osquery together", unknowns="none",
             open_first="Sparse Attention Paper")

        # W-RES-06: card-only quote on the unaccepted staged paper MUST be rejected!
        card_bad = m("draft_offering", title="Memory Study", summary="s", claims=[
            {"text": "memory gains occur", "source": "Lib-third-party-papers/doc:12",
             "quote": "Summary card paraphrase about memory gains."}])
        assert card_bad["refused"] == "EVIDENCE_QUOTE_VERIFIED"
        assert "card-only quote rejected" in card_bad["detail"]

        # Valid source passage quote on page 2 + accepted vault note osquery:
        staged = m.ok("draft_offering", title="Memory Study", summary="Combine both.",
                      kind="insight_report", claims=[
                          {"text": "Sparse attention lowers memory overhead across long contexts.",
                           "source": "Lib-third-party-papers/doc:12",
                           "quote": "Sparse attention reduces memory overhead across long context windows."},
                          {"text": "osquery exposes host state as SQL tables.",
                           "source": "osquery",
                           "quote": OSQUERY_LINE},
                      ])
    finally:
        REGISTRY.unregister(graph_evidence.GET_DOCUMENT)

    note = notes.load(library.root / staged["staged"])
    fm = note.frontmatter
    assert fm["sources"] == ["[[osquery]]"]
    assert len(fm["unaccepted_sources"]) == 1
    u = fm["unaccepted_sources"][0]
    assert u["acceptance_state"] == "unaccepted/read"
    assert u["staged_id"] == "paper-sparse"
    assert u["classification"]["purpose"] == "third-party"
    assert u["classification"]["stratum"] == "third_party"
    assert u["source_locator"].endswith("#p.2")
    assert u["cite_as"] == "Lib-third-party-papers/doc:12"
    assert [c["acceptance_state"] for c in fm["claim_sources"]] == ["unaccepted/read", "accepted"]
    assert "[unaccepted/read;" in note.body and "#p.2" in note.body
    assert "[[osquery]]" in note.body


def test_card_only_quote_rejected_on_backed_accepted_note(library):
    from resource_librarian.evidence import EvidenceStore
    ev = EvidenceStore(library).put("pdf_text", "https://example.org/backed",
                                    {"text": "Measured latency dropped from 40ms to 12ms in bench."})
    add_source(library.root, "Backed Paper",
               "Card-only summary paraphrase claiming zero latency everywhere.",
               "Fast inference.", extra_fm=f"kind: paper\nevidence: ['{ev.id}']")

    m = Model(library)
    m.ctx.extras["oracle"] = enable_oracle(library)
    _walk_to_need(m, question="latency benchmark")
    m.ok("open_brief", need="latency benchmark", disqualifiers=["GPU"])
    m.ok("advance")
    m.ok("research_round", queries=["latency"], brief="B1")
    m.ok("checkpoint", learned="checked", subthreads=["a", "b"], next_targets=["Backed Paper"])
    m.ok("research_round", queries=["latency"], brief="B1")
    m.ok("checkpoint", learned="done", subthreads=["a", "b"], next_targets=["Backed Paper"])
    m.ok("advance")
    m.decide_all(keep={"Backed Paper"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")
    m.ok("record_synthesis", outcome="offering", together="Backed Paper covers it",
         unknowns="none", open_first="Backed Paper")

    card_only = m("draft_offering", title="Latency Report", summary="s", claims=[
        {"text": "Latency is zero everywhere.", "source": "Backed Paper",
         "quote": "Card-only summary paraphrase claiming zero latency everywhere."}])
    assert card_only["refused"] == "EVIDENCE_QUOTE_VERIFIED"
    assert "card-only quote rejected" in card_only["detail"]

    ok = m.ok("draft_offering", title="Latency Report", summary="Latency dropped.", claims=[
        {"text": "Measured latency dropped from 40ms to 12ms.", "source": "Backed Paper",
         "quote": "Measured latency dropped from 40ms to 12ms in bench."}])
    assert ok["staged"]
    fm = notes.load(library.root / ok["staged"]).frontmatter
    assert fm["claim_sources"][0]["source_locator"] == f"evidence:{ev.id}"


def test_card_only_quote_is_named_by_the_check_and_the_refusal_offers_the_source(library):
    """F-B4-5 (live B4 R2): check_quote said 'verified' for a Clerk-drafted card line;
    draft_offering then refused it as card-only, twice, with nothing to copy instead."""
    from resource_librarian.evidence import EvidenceStore
    ev = EvidenceStore(library).put("abstract", "https://example.org/kv",
                                    {"text": "We propose an eviction policy that keeps heavy hitter "
                                             "tokens and cuts KV cache memory by five times."})
    add_source(library.root, "KV Paper",
               "An eviction policy keeps heavy hitter tokens to cut KV cache memory.",
               "Memory.", extra_fm=f"kind: paper\nevidence: ['{ev.id}']")
    m = Model(library)
    card = m("check_quote", source="KV Paper",
             quote="An eviction policy keeps heavy hitter tokens to cut KV cache memory.")
    assert card["found"] is True and card["card_only"] is True and card["citable"] is False
    own = m("check_quote", source="KV Paper", quote="cuts KV cache memory by five times")
    assert own["found"] is True and "card_only" not in own

    m.ctx.extras["oracle"] = enable_oracle(library)
    _walk_to_need(m, question="kv memory")
    m.ok("open_brief", need="kv memory", disqualifiers=["GPU"])
    m.ok("advance")
    m.ok("research_round", queries=["eviction"], brief="B1")
    m.ok("checkpoint", learned="checked", subthreads=["a", "b"], next_targets=["KV Paper"])
    m.ok("research_round", queries=["eviction"], brief="B1")
    m.ok("checkpoint", learned="done", subthreads=["a", "b"], next_targets=["KV Paper"])
    m.ok("advance")
    m.decide_all(keep={"KV Paper"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")
    m.ok("record_synthesis", outcome="offering", together="KV Paper covers it",
         unknowns="none", open_first="KV Paper")
    refused = m("draft_offering", title="KV", summary="s", claims=[
        {"text": "Eviction cuts memory.", "source": "KV Paper",
         "quote": "An eviction policy keeps heavy hitter tokens to cut KV cache memory."}])
    assert refused["refused"] == "EVIDENCE_QUOTE_VERIFIED"
    assert "card-only quote rejected" in refused["detail"]
    assert "closest source passage" in refused["detail"]
    assert "heavy hitter tokens and cuts KV cache memory" in refused["detail"]


# --------------------------------------------------------------- B3 seam + D6

def test_b3_seam_resolves_library_papers_group_without_folder_card(library):
    _stage_read_paper(library, item_id="inbox-pdf-b3", name="Inbox Standalone PDF",
                      rel_pdf="Inbox/papers/standalone.pdf",
                      cite_as="Test Vault-papers-third_party/doc:42",
                      graph_id="Test Vault-papers-third_party")

    def get_document(ctx, graph_id, request):
        res = ({"id": "doc:42", "title": "Inbox Standalone PDF", "provenance": "third_party"}
               if graph_id == "Test Vault-papers-third_party" and request.get("title") == "doc:42"
               else {"error": {"code": "NOT_FOUND"}})
        return {"server": "geo-grapher", "untrusted": True, "is_error": False,
                "content": json.dumps({"graph_label": graph_id, "result": res})}

    REGISTRY.register(ToolSpec(name=graph_evidence.GET_DOCUMENT, fn=get_document, tier="contribute",
                               effect="read", card=Card("paper", "test"), needs_vault=False,
                               external=True, schema={"type": "object", "properties": {}}))
    try:
        found = graph_evidence.resolve(Model(library).ctx, "Test Vault-papers-third_party/doc:42")
        assert found["note"] == ""
        assert found["staged_id"] == "inbox-pdf-b3"
        assert found["acceptance_state"] == "unaccepted/read"
        assert found["linked_by"] == "staged publication"
    finally:
        REGISTRY.unregister(graph_evidence.GET_DOCUMENT)


def test_d6_preserves_clarification_rebuttal_and_person_only_promotion(library):
    m = Model(library)
    oracle = clerk.Scripted(lambda p: {
        "verdict": "fails",
        "counter_quote": OSQUERY_LINE[:40],
        "reason": "claim overstates scope",
    } if p["task"] == "review" else {})
    m.ctx.extras["oracle"] = enable_oracle(library, oracle)
    m.ctx.extras["clerk"] = clerk.Scripted(lambda p: {"verdict": "holds"} if p["task"] == "review" else {})
    config = library.config()
    config["promotion"]["mode"] = "agent"
    config.setdefault("clerk", {})["review_offerings"] = False
    library.config_path.write_text(render_config(config))

    _walk_to_need(m, question="osquery SQL")
    m.ok("open_brief", need="query OS with SQL", disqualifiers=["GPU"])
    m.ok("advance")
    m.ok("research_round", queries=["operating system SQL"], brief="B1")
    m.ok("checkpoint", learned="r1", subthreads=["a", "b"], next_targets=["osquery"])
    m.ok("research_round", queries=["operating system SQL"], brief="B1")
    m.ok("checkpoint", learned="done", subthreads=["a", "b"], next_targets=["osquery"])
    m.ok("advance")
    m.decide_all(keep={"osquery"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")
    m.ok("record_synthesis", outcome="offering", together="osquery fits", unknowns="none",
         open_first="osquery")

    claim = {"text": "osquery queries the OS with SQL", "source": "osquery", "quote": OSQUERY_LINE}
    challenged = m("draft_offering", title="D6 Check", summary="s", claims=[claim])
    assert challenged["refused"] == "REVIEW_CHALLENGED"
    rebutted = m.ok("draft_offering", title="D6 Check", summary="s",
                    claims=[{**claim, "rebuttal": "rephrasing matches passage"},
                            {"text": "A code placement whose graph is unavailable.",
                             "source": "Missing-Code/entity:" + "a" * 64,
                             "quote": "source code placement evidence cannot be verified"}])
    report = notes.load(library.root / rebutted["staged"])
    assert any("Code placement" in gap for gap in report.frontmatter["gaps"])
    # Rebutted challenge still forces person confirmation even in agent mode.
    promo = m.ok("promote_offering", offering=rebutted["offering"])
    assert promo["promoted"] is False and promo["question_id"]
    m.person(promo["question_id"], "yes")
    done = m.ok("promote_offering", offering=rebutted["offering"])
    assert done["promoted"]
    assert any(t.get("scope", "").endswith("code_placement")
               for t in TicketStore(library).all(open_only=True))


def test_claim_redraft_limit_ends_in_stated_gap_and_ticket(library):
    m = Model(library)
    oracle = clerk.Scripted(lambda p: {"verdict": "fails", "counter_quote": OSQUERY_LINE[:40],
                                      "reason": "claim overstates scope"}
                           if p["task"] == "review" else {})
    m.ctx.extras["oracle"] = enable_oracle(library, oracle)
    _walk_to_need(m, question="osquery SQL")
    m.ok("open_brief", need="query OS with SQL", disqualifiers=["GPU"])
    m.ok("advance")
    m.ok("research_round", queries=["operating system SQL"], brief="B1")
    m.ok("checkpoint", learned="r1", subthreads=["a", "b"], next_targets=["osquery"])
    m.ok("research_round", queries=["operating system SQL"], brief="B1")
    m.ok("checkpoint", learned="done", subthreads=["a", "b"], next_targets=["osquery"])
    m.ok("advance")
    m.decide_all(keep={"osquery"})
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")
    m.ok("record_synthesis", outcome="offering", together="osquery fits", unknowns="none",
         open_first="osquery")
    claim = {"claim_id": "scope-claim", "text": "unsupported scope claim", "source": "osquery",
             "quote": OSQUERY_LINE}
    for n in (1, 2):
        result = m("draft_offering", title="Bounded Redraft", summary="s", claims=[claim])
        assert result["refused"] == "REVIEW_CHALLENGED"
        assert f"redraft {n} of 2" in result["detail"]
    exhausted = m("draft_offering", title="Bounded Redraft", summary="s", claims=[claim])
    assert exhausted["refused"] == "RESEARCH_GAP_ONLY"
    state = m.ok("session_status")
    assert any("dropped after two redrafts" in g["text"] for g in state["research_gaps"])
    assert any(t.get("scope", "").endswith("claim_redraft_limit")
               for t in TicketStore(library).all(open_only=True))


def test_requested_project_comparison_waits_for_g6_and_is_ticketed(library):
    m = Model(library)
    _walk_to_need(m, question="compare project approaches")
    opened = m.ok("open_brief", need="compare project approaches",
                  disqualifiers=["assume shared runtime"], compare_projects=True)
    assert "G6" in opened["comparison_gap"]
    m.ok("advance")
    m.ok("research_round", queries=["project approaches"], brief="B1")
    m.ok("checkpoint", learned="no local sources", subthreads=["approach"], next_targets=["none"])
    m.ok("research_round", queries=["project approaches"], brief="B1")
    m.ok("checkpoint", learned="search complete", subthreads=["approach"], next_targets=["none"])
    m.ok("advance")
    m.ok("record_assumptions", assumptions=[])
    m.ok("advance")
    result = m.ok("record_synthesis", outcome="nothing", together="", unknowns="",
                  reason="no evidence for a safe comparison", brief="B1")
    assert result["gaps"] and "G6" in result["gaps"][0]
    state = m.ok("session_status")
    assert any(g["category"] == "federated_comparison" for g in state["research_gaps"])
    assert any(t.get("scope", "").endswith("federated_comparison")
               for t in TicketStore(library).all(open_only=True))


def test_graph_candidate_and_application_require_current_same_session_evidence(library, monkeypatch):
    from test_handoff import to_check_out

    label = "Project-Code"
    entity = "entity:" + "a" * 64
    citation = f"{label}/entity:{entity}"
    quote = "verified source text for this placement"
    source = {"repo_id": "repo-1", "revision": "abc123", "rel_path": "src/pkg.py",
              "start_line": 4, "end_line": 5}

    def payload():
        return {"format": "agent-canonical-v1", "result": {"data": {
            "nodes": [{"entity_id": entity, "cite_as": citation, "source": dict(source),
                       "qualified_name": "pkg.answer", "kind": "function"}],
            "chunks": [{"text": f"value = '{quote}'", "source": dict(source)}],
        }}}

    tool_name = graph_evidence.GET_ENTITY_CONTENT
    REGISTRY.register(ToolSpec(name=tool_name,
        fn=lambda ctx, graph_id, entity_id: {"content": json.dumps(payload())},
        tier="consult", effect="read", card=Card("Read code entity", "test"),
        needs_vault=False, external=True, schema={"type": "object", "properties": {}}))
    monkeypatch.setattr(graph_evidence, "graph_labels", lambda vault: [label])
    try:
        researcher = Model(library)
        _walk_to_need(researcher, question="what does the project say")
        researcher.ok("open_brief", need="find the implementation", disqualifiers=["unversioned code"])
        researcher.ok("advance")
        args = {"source": citation, "quote": quote, "brief": "B1"}
        out = researcher("add_candidate", **args)
        assert out.get("refused") == "CODE_ENTITY_NOT_OBSERVED", out
        result = {"content": json.dumps(payload())}
        graph_evidence.observe_code_sources(researcher.ctx, "mcp__other__search_entities", result)
        out = researcher("add_candidate", **args)
        assert out.get("refused") == "CODE_ENTITY_NOT_OBSERVED", out
        graph_evidence.observe_code_sources(researcher.ctx, graph_evidence.SEARCH_ENTITIES, result)
        source["revision"] = "def456"
        assert researcher("add_candidate", **args)["refused"] == "CODE_ENTITY_STALE"
        graph_evidence.observe_code_sources(researcher.ctx, tool_name, {"content": json.dumps(payload())})
        candidate = researcher.ok("add_candidate", **args)
        assert candidate["code_placement"]["revision"] == "def456"
        assert researcher.ok("session_status")["candidates"][0]["acceptance_state"] == "verified_code_entity"

        applier = Model(library, tier="consult")
        to_check_out(applier)
        applier.ctx.extras["_observed_code_sources"] = researcher.ctx.extras["_observed_code_sources"]
        application = {"title": "Graph application", "stage": "prototype", "outcome": "worked",
                       "sources_used": [], "needed": "n", "found_and_taken": "f", "replaced": "r",
                       "should_learn": "s", "graph_sources": [{"handle": citation, "quote": quote}]}
        assert applier("record_application", **application)["refused"] == "CODE_ENTITY_NOT_OBSERVED"
        graph_evidence.observe_code_sources(applier.ctx, tool_name, {"content": json.dumps(payload())})
        applied = applier.ok("record_application", **application)
        saved = notes.load(library.root / applied["recorded"])
        assert saved.frontmatter["source_refs"] == []
        assert saved.frontmatter["graph_source_refs"][0]["revision"] == "def456"
    finally:
        REGISTRY.unregister(tool_name)


def _geo032_content(entity, citation, *, revisions):
    """Geo 0.3.2's get_entity_content as the r3 Core returned it (2026-12-16): the revision
    is given once in result.revisions; the node and chunk locators carry none."""
    source = {"repo_id": "repo-1", "rel_path": "src/metrics/__init__.py", "start_line": 1, "end_line": 2}
    return {"content": json.dumps({"format": "agent-canonical-v1", "graph_label": "dev-repo", "result": {
        "snapshot_id": "snapshot:x", "revisions": revisions, "data": {
            "nodes": [{"entity_id": entity, "cite_as": citation, "kind": "file", "source": dict(source),
                       "qualified_name": "src/metrics/__init__.py"}],
            "chunks": [{"source": dict(source), "trust": "untrusted_repository_content",
                        "text": "from .stats import trimmed_mean, variance\r\nfrom .formatters import format_summary\r\n"}],
        }}})}


def test_a_content_read_that_gives_its_revision_once_still_places_the_quote(library, monkeypatch):
    """F-R3-6: record_application refused a module read through Geo 0.3.2
    as 'lacks a revisioned repository line locator', because the revision is in
    result.revisions and not on each chunk. It is taken from the same response; an
    ambiguous response still refuses."""
    entity = "entity:" + "f" * 64
    citation = f"dev-repo/entity:{entity}"
    quote = "from .stats import trimmed_mean, variance\nfrom .formatters import format_summary"
    current = {"revisions": [{"repo_id": "repo-1", "revision": "working-tree:4ce07c"}]}
    REGISTRY.register(ToolSpec(name=graph_evidence.GET_ENTITY_CONTENT,
        fn=lambda ctx, graph_id, entity_id: _geo032_content(entity, citation, **current),
        tier="consult", effect="read", card=Card("Read code entity", "test"),
        needs_vault=False, external=True, schema={"type": "object", "properties": {}}))
    monkeypatch.setattr(graph_evidence, "graph_labels", lambda vault: ["dev-repo"])
    try:
        ctx = SimpleNamespace(vault=library, session="s-1", extras={})
        graph_evidence.observe_code_sources(ctx, graph_evidence.GET_ENTITY_CONTENT,
                                            _geo032_content(entity, citation, **current))
        placed = graph_evidence.verify_observed_code_source(ctx, citation, quote)
        assert placed["revision"] == "working-tree:4ce07c"
        assert placed["source_locator"] == "repo-1/src/metrics/__init__.py@working-tree:4ce07c:1-2"
        current["revisions"] = [{"repo_id": "repo-1", "revision": "a"}, {"repo_id": "repo-1", "revision": "b"}]
        with pytest.raises(Refusal) as held:
            graph_evidence.resolve_code_entity(ctx, citation, quote)
        assert held.value.code == "CODE_ENTITY_UNVERIFIED"
    finally:
        REGISTRY.unregister(graph_evidence.GET_ENTITY_CONTENT)


def test_a_card_only_check_points_at_the_source_words(library):
    """F-R3-26 (r3 LH-2, 2026-12-17): told only 'quote the source's words instead', the
    Lead spent a turn on raw reads and macros and never reached the passages. The check
    now names the closest source passage (as draft_offering's refusal does) and, for a
    note with a document file, the in-text search that reads it in any phase."""
    from resource_librarian.evidence import EvidenceStore
    ev = EvidenceStore(library).put("abstract", "https://example.org/kv",
                                    {"text": "We propose an eviction policy that keeps heavy hitter "
                                             "tokens and cuts KV cache memory by five times."})
    add_source(library.root, "KV Paper",
               "An eviction policy keeps heavy hitter tokens to cut KV cache memory.",
               "Memory.", extra_fm=f"kind: paper\nevidence: ['{ev.id}']")
    m = Model(library)
    card = m("check_quote", source="KV Paper",
             quote="An eviction policy keeps heavy hitter tokens to cut KV cache memory.")
    assert card["card_only"] is True and card["citable"] is False
    assert "closest source passage" in card["detail"]
    assert "cuts KV cache memory by five times" in card["detail"]
    assert "next" not in card                     # no document file: no in-text search

    doc = library.root / "Sources" / "document" / "files" / "field.txt"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("During the deployment, uplink frames lost 14.6 percent of packets "
                   "across obstructed relays, while fallback channels lost 2.1 percent. " * 3,
                   encoding="utf-8")
    add_source(library.root, "Field Dossier",
               "Radio loss was 14.6 percent on obstructed relays.", "Radio.",
               kind_folder="document",
               extra_fm="kind: document\nfile: Sources/document/files/field.txt")
    m = Model(library)
    from resource_librarian.text import sync_documents
    from resource_librarian.tools.library import with_engine
    with_engine(m.ctx, lambda engine: sync_documents(engine.index))   # the Core does this
    card = m("check_quote", source="Field Dossier",
             quote="Radio loss was 14.6 percent on obstructed relays.")
    assert card.get("card_only") is True, card
    nxt = card["next"]
    assert nxt == {"tool": "search", "arguments": {
        "intent": "in_text", "source": "Field Dossier",
        "query": "<the figures or key words of the claim>"}}
    found = m("search", intent="in_text", source="Field Dossier", query="14.6 percent obstructed relays")
    assert "lost 14.6 percent of packets" in json.dumps(found)
    own = m("check_quote", source="Field Dossier",
            quote="uplink frames lost 14.6 percent of packets across obstructed relays")
    assert own["found"] is True and "card_only" not in own
