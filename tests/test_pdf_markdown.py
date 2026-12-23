"""PDF cleanup (pdf_markdown.py) and the pdf_to_markdown tool: batching joins
back up whole, the model is the library's [services] cleanup setting (never its own
[clerk] route), and the tool writes a clean .md sibling."""
from __future__ import annotations

import threading
from dataclasses import dataclass

import pytest

from resource_librarian import pdf_markdown, text, tools  # noqa: F401 (registers tools)
from resource_librarian.providers import Reply
from resource_librarian.registry import REGISTRY, Context


@dataclass
class FakeEndpoint:
    """Echoes back what it was asked to clean, tagged so a test can tell
    batches apart - never a real network call."""
    calls: list[dict] | None = None

    def __post_init__(self):
        if self.calls is None:
            self.calls = []

    def chat(self, system, messages, tools, max_tokens=4096, temperature=None):
        self.calls.append({"system": system, "user": messages[0]["content"],
                           "max_tokens": max_tokens})
        return Reply(text=f"CLEANED[{messages[0]['content']}]")


def test_batch_pages_groups_under_the_char_limit():
    pages = ["a" * 4000, "b" * 4000, "c" * 100]
    batches = pdf_markdown.batch_pages(pages, batch_chars=6000)
    assert batches == ["a" * 4000 + "\n\n" + "b" * 4000, "c" * 100]


def test_batch_pages_of_nothing_is_nothing():
    assert pdf_markdown.batch_pages([]) == []


def test_clean_document_batches_cleans_and_joins():
    fake = FakeEndpoint()
    pages = ["Page one raw text.", "Page two raw text."]
    markdown, batches = pdf_markdown.clean_document(pages, fake)
    assert batches == 1        # both pages fit in one 6000-char batch
    assert markdown == "CLEANED[Page one raw text.\n\nPage two raw text.]"
    assert fake.calls[0]["system"] == pdf_markdown.CLEANUP_SYSTEM


def test_clean_document_never_summarises_in_its_own_instruction():
    # The one thing this must never regress on porting: the system prompt
    # still tells the model not to add or shorten anything.
    assert "do not" in pdf_markdown.CLEANUP_SYSTEM.lower()
    assert "summar" in pdf_markdown.CLEANUP_SYSTEM.lower()


def test_endpoint_is_always_deepinfra_never_the_vaults_own_clerk():
    ep = pdf_markdown.endpoint()
    assert ep.name == "deepinfra"
    assert ep.model == pdf_markdown.MODEL == "deepseek-ai/DeepSeek-V4-Flash-0731"


def test_pdf_to_markdown_tool_writes_hidden_generated_work(vault, monkeypatch):
    pdf_path = vault.root / "Inbox" / "book.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4 not a real pdf, extraction is mocked below")

    monkeypatch.setattr(text, "extract",
                        lambda path, cache_dir: text.Extraction(pages=["Raw page one.",
                                                                       "Raw page two."]))
    fake = FakeEndpoint()
    monkeypatch.setattr(pdf_markdown, "endpoint", lambda vault=None: fake)

    ctx = Context(tier="contribute", vault=vault)
    result = REGISTRY.call("pdf_to_markdown", {"file": "Inbox/book.pdf"}, ctx)
    assert "error" not in result, result
    assert result["path"].startswith('.librarian/conversions/')
    assert result["pages"] == 2 and result["batches"] == 1
    written = (vault.root / result['path']).read_text(encoding="utf-8")
    assert written == "CLEANED[[page 1]\nRaw page one.\n\n[page 2]\nRaw page two.]"


def test_pdf_cleanup_person_recovery_waits_for_terminal_dispatch(vault, monkeypatch):
    from resource_librarian import deepinfra_api
    from resource_librarian import usage_log
    from resource_librarian.financial_recovery import list_recoveries, resolve

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setattr(usage_log, "estimate_call_usd", lambda *_args, **_kwargs: 0.01)
    monkeypatch.setattr(deepinfra_api, "model_pricing", lambda model: {
        "ok": True, "model": model, "usd_per_mtok_in": 1.0, "usd_per_mtok_out": 2.0,
    })
    path = vault.root / "Inbox" / "book.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 offline source")
    monkeypatch.setattr(text, "extract", lambda *_args: text.Extraction(pages=["Raw paid page."]))
    entered, finish = threading.Event(), threading.Event()
    provider_calls = []

    class BlockingEndpoint(FakeEndpoint):
        def chat(self, *args, **kwargs):
            provider_calls.append(1)
            entered.set()
            assert finish.wait(5)
            return Reply(text="Cleaned offline page.", usage={"estimated_cost_usd": 0.01},
                         request_id="offline-cleanup")

    monkeypatch.setattr(pdf_markdown, "endpoint", lambda _vault=None: BlockingEndpoint())
    tool_ctx = Context(tier="contribute", vault=vault)
    person = Context(tier="curate", vault=vault,
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})
    outcomes = []

    def run_tool():
        try:
            outcomes.append(REGISTRY.call("pdf_to_markdown", {"file": "Inbox/book.pdf"}, tool_ctx))
        except BaseException as exc:
            outcomes.append({"raised": type(exc).__name__, "detail": str(exc)})

    worker = threading.Thread(target=run_tool)
    worker.start()
    assert entered.wait(5), outcomes
    rid = next(row["id"] for row in reversed(usage_log._read_reservation_entries(vault))
               if row.get("type") == "reserve")
    active = next(row for row in list_recoveries(person)["reservations"]
                  if row["owner"] == "core" and row["reservation_id"] == rid)
    assert active["operation_active"] is True
    with pytest.raises(usage_log.ReservationTransitionConflict, match="active"):
        resolve(person, "core", rid, "not_sent", "The fake cleanup request is still running.")

    reserve_row = next(row for row in usage_log._read_reservation_entries(vault)
                       if row.get("id") == rid and row.get("type") == "reserve")
    real_fsync = usage_log.os.fsync
    failed = False

    def fail_confirmation_once(fd):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("injected PDF cleanup duplicate confirmation failure")
        return real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(usage_log, "reserve_budget", lambda *_args, **_kwargs: {
            "id": rid, "estimate_usd": reserve_row["amount"],
        })
        patch.setattr(usage_log.os, "fsync", fail_confirmation_once)
        duplicate = REGISTRY.call("pdf_to_markdown", {"file": "Inbox/book.pdf"}, tool_ctx)

    assert "error" in duplicate and provider_calls == [1]
    still_active = [row for row in usage_log._read_reservation_entries(vault)
                    if row.get("id") == rid]
    assert [row["type"] for row in still_active] == ["reserve", "dispatch"]
    unchanged_owner = next(row for row in list_recoveries(person)["reservations"]
                           if row["owner"] == "core" and row["reservation_id"] == rid)
    assert unchanged_owner["operation_active"] is True and unchanged_owner["state"] == "active"

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and outcomes and "error" not in outcomes[0]
    completed = next(row for row in list_recoveries(person)["reservations"]
                     if row["owner"] == "core" and row["reservation_id"] == rid)
    assert completed["operation_active"] is False and completed["state"] == "charged"


def test_pdf_to_markdown_tool_refuses_a_non_pdf(vault):
    (vault.root / "Inbox").mkdir(exist_ok=True)
    (vault.root / "Inbox" / "notes.txt").write_text("hello")
    ctx = Context(tier="contribute", vault=vault)
    result = REGISTRY.call("pdf_to_markdown", {"file": "Inbox/notes.txt"}, ctx)
    assert "not a PDF" in result.get("detail", "")


def test_pdf_to_markdown_tool_refuses_outside_the_vault(vault):
    ctx = Context(tier="contribute", vault=vault)
    result = REGISTRY.call("pdf_to_markdown", {"file": "../../etc/passwd"}, ctx)
    assert "error" in result


def test_parts_are_cleaned_at_once_in_page_order_and_say_how_far_they_are():
    """A 14-part report sat on 'parse' for minutes."""
    fake = FakeEndpoint()
    pages = [f"page {i} " + "x" * 6000 for i in range(5)]
    heard = []
    markdown, batches = pdf_markdown.clean_document(pages, fake, progress=heard.append)
    assert batches == 5 and len(fake.calls) == 5
    assert [markdown.index(f"page {i}") for i in range(5)] == sorted(
        markdown.index(f"page {i}") for i in range(5))
    assert heard[0] == "cleaning the PDF's text: 0 of 5 parts"
    assert heard[-1] == "cleaning the PDF's text: 5 of 5 parts" and len(heard) == 6


def test_the_batch_banner_shows_a_steps_progress(vault, monkeypatch):
    from resource_librarian import batch
    from resource_librarian.workflows import RunStore
    runs = RunStore(vault)
    runs.append("batch-x", {"type": "started", "name": "approved batch",
                            "kind": "batch", "items": ["a"]})
    runs.append("batch-x", {"type": "stage", "item": "a", "stage": "parse"})
    runs.append("batch-x", {"type": "progress", "item": "a", "stage": "parse",
                            "detail": "cleaning the PDF's text: 3 of 9 parts"})
    monkeypatch.setattr(batch, "live", lambda v: "batch-x")
    assert batch.status(vault, "batch-x")["current"] == {
        "item": "a", "stage": "parse", "detail": "cleaning the PDF's text: 3 of 9 parts"}


def test_progress_is_reported_on_the_callers_thread_only():
    """2026-11-16: in the approved batch, progress goes through the vault writer that runs this
    tool; reported from a pool thread it deadlocked the Core once every part had come back."""
    import threading
    caller = threading.current_thread()
    fake = FakeEndpoint()
    pages = [f"page {i} " + "x" * 6000 for i in range(4)]
    threads = []
    markdown, batches = pdf_markdown.clean_document(
        pages, fake, progress=lambda message: threads.append(threading.current_thread()))
    assert batches == 4 and len(threads) == 5 and all(t is caller for t in threads)
    assert [markdown.index(f"page {i}") for i in range(4)] == sorted(markdown.index(f"page {i}") for i in range(4))


def test_the_cleanup_model_is_a_library_setting_not_a_constant(vault):
    """Model choices belong in configuration."""
    assert pdf_markdown.route(vault) == ("deepinfra", pdf_markdown.MODEL)          # default unchanged
    vault.set_setting("services", "cleanup", "deepinfra:google/gemma-4-26B-A4B-it")
    assert pdf_markdown.route(vault) == ("deepinfra", "google/gemma-4-26B-A4B-it")
    assert pdf_markdown.endpoint(vault).model == "google/gemma-4-26B-A4B-it"
    vault.set_setting("services", "cleanup", "nowhere:some/model")
    with pytest.raises(ValueError, match="cleanup"):
        pdf_markdown.route(vault)
