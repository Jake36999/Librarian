"""Reconciliation (29 November): Track F's exemptions, without weakening the injection defence elsewhere.

Ingestion decisions and Core-verified offerings are not gated by a source's provenance.
Every other canonical write after reading a source that is neither owner-created nor
generated still needs the person's review, as before Track F. Track F had kept it only when one of six
instruction phrases appeared, and its own note says a detector's silence is never a safety verdict.
"""
from dataclasses import replace

import pytest

from resource_librarian import access, tools  # noqa: F401
from resource_librarian.registry import Context, REGISTRY
from resource_librarian.rules import Refusal
from resource_librarian.session import SessionStore
from resource_librarian.staging import StagingStore


def _session(vault, authorship):
    store = SessionStore(vault)
    session = store.new("explore")
    store.append(session.id, {"type": "message", "role": "user", "text": "before"})
    store.append(session.id, {"type": "source_read", "sources": ["src-1"],
                              "provenance": [{"handle": "src-1", "authorship": authorship}]})
    return store, session, replace(Context(tier="contribute", vault=vault, extras={}), session=session.id)


@pytest.mark.parametrize("tool", ["write_note", "project_edit"])
@pytest.mark.parametrize("authorship", ["third_party", None])
def test_other_canonical_writes_after_unverified_reads_still_need_the_person(vault, tool, authorship):
    store, session, ctx = _session(vault, authorship)
    assert store.load(session.id).unverified_sources == ["src-1"]
    assert store.load(session.id).taint_sources == []           # no instruction phrase: not "risk"
    with pytest.raises(Refusal, match="COMPOSITION_REFUSED"):
        access.publication_guard(REGISTRY.get(tool), {}, ctx)


@pytest.mark.parametrize("authorship", ["owner_created", "generated"])
def test_owner_created_and_generated_reads_need_no_review(vault, authorship):
    _store, _session_, ctx = _session(vault, authorship)
    assert access.publication_guard(REGISTRY.get("write_note"), {}, ctx) == []


def test_ingestion_decisions_stay_exempt_after_unverified_reads(vault):
    StagingStore(vault).add({"id": "s1", "kind": "source", "status": "staged", "name": "S", "history": []})
    _store, _session_, ctx = _session(vault, "third_party")
    assert access.publication_guard(REGISTRY.get("staging_decide"),
                                    {"item_ids": ["s1"], "decision": "accept"}, ctx) == []
    assert access.publication_guard(REGISTRY.get("folder_accept_policy"), {"root": "x"}, ctx) == []


def test_the_persons_clear_lifts_the_review_and_a_branch_keeps_it(vault):
    store, session, ctx = _session(vault, "third_party")
    child = store.copy_through(session.id, 0)
    assert store.load(child).unverified_sources == ["src-1"]
    store.append(session.id, {"type": "taint_clear", "by": "person", "sources": ["src-1"]})
    assert store.load(session.id).review_sources == []
    assert access.publication_guard(REGISTRY.get("write_note"), {}, ctx) == []
