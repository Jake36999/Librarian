import io
import json
import threading
import urllib.error
import urllib.request

import pytest

from resource_librarian import embed
from resource_librarian.embed import VectorSearch
from resource_librarian.index import Index
from resource_librarian.search import Engine, search

from conftest import add_source
from test_app import served  # noqa: F401  (fixture)


def test_cache_is_by_content(vault):
    path = add_source(vault.root, "Alpha", "parses SQL lineage")
    add_source(vault.root, "Beta", "draws pictures")
    with Index(vault) as ix:
        ix.refresh()
        vs = VectorSearch.from_spec(ix, "hash:64")
        first = vs.sync()
        assert first > 0 and vs.sync() == 0
        path.rename(path.with_name("Alpha Renamed.md"))
        ix.refresh()
        assert vs.sync() == 0                    # same text, same vectors
        names, why = vs.search("SQL lineage")
        assert why == "" and names[0] == "Alpha Renamed"


def test_a_renamed_sources_document_text_keeps_its_vectors(vault):
    """MF-014: the attachment's text moves with its note, so its vectors are still used:
    a prune finds nothing to drop and nothing needs embedding again."""
    from resource_librarian.text import sync_documents
    doc = vault.root / "Sources" / "document" / "files" / "manual.txt"
    doc.parent.mkdir(parents=True)
    doc.write_text("The calibration procedure uses a reference thermistor. " * 6)
    path = add_source(vault.root, "Manual", "A device manual.", kind_folder="document",
                      extra_fm="file: Sources/document/files/manual.txt")
    with Index(vault) as ix:
        ix.refresh()
        sync_documents(ix)
        vs = VectorSearch.from_spec(ix, "hash:64")
        assert vs.sync() > 0

        def text_vectors():
            return ix.conn.execute(
                "SELECT COUNT(*) FROM chunk c JOIN note n ON n.path = c.path JOIN embedding e "
                "ON e.hash = c.hash AND e.model = ? WHERE c.role = 'document'",
                (vs.model,)).fetchone()[0]

        before = text_vectors()
        assert before > 0
        path.rename(path.with_name("Field Manual.md"))
        ix.refresh()
        assert vs.prune() == 0 and vs.sync() == 0
        assert text_vectors() == before


def test_unavailable_is_loud(vault):
    add_source(vault.root, "Alpha", "x")
    with Index(vault) as ix:
        ix.refresh()
        vs = VectorSearch.from_spec(ix, "nonsense:model")
        engine = Engine(ix, vault.config()["heuristics"], vs)
        r = search(engine, "x")
        assert r.partial and "vectors unavailable" in r.notes[0]


def test_vectors_join_the_fusion(vault):
    add_source(vault.root, "Alpha", "lineage of warehouse tables")
    with Index(vault) as ix:
        ix.refresh()
        engine = Engine(ix, vault.config()["heuristics"], VectorSearch.from_spec(ix, "hash:64"))
        r = search(engine, "lineage")
        assert r.results and not r.partial


def test_reviewed_hosted_embedding_contract_uses_distinct_document_and_query_forms(monkeypatch):
    """EmbeddingGemma's card distinguishes corpus text from a query.

    This is a deterministic transport fixture, not a provider call.  It
    protects the adapter rule that query prefixes never leak into indexed
    passages (and vice versa).
    """
    seen: list[dict] = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout=0):
        payload = json.loads(request.data)
        seen.append(payload)
        vectors = [[0.25] * 768 for _ in payload["input"]]
        return Reply(json.dumps({"data": [
            {"index": i, "embedding": vector} for i, vector in enumerate(vectors)]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")
    document = embed._api_encoder("deepinfra", "google/embeddinggemma-300m",
                                  representation_kind="document")
    query = embed._api_encoder("deepinfra", "google/embeddinggemma-300m",
                               representation_kind="query")
    assert len(document(["A source passage"])[0]) == 768
    assert len(query(["find a source"])[0]) == 768
    assert [row["input"] for row in seen] == [["title: none | text: A source passage"],
                                                ["task: search result | query: find a source"]]
    assert [row["encoding_format"] for row in seen] == ["float", "float"]


def test_representation_change_requires_a_fresh_embedding_pass(vault):
    """Old raw vectors cannot be treated as prefixed model-card vectors."""
    pytest.importorskip("numpy")
    import numpy as np

    add_source(vault.root, "Alpha", "parses SQL lineage")
    with Index(vault) as ix:
        ix.refresh()

        def encode(texts):
            return np.ones((len(texts), 4), dtype="float32")

        spec = "api:deepinfra:BAAI/bge-m3"
        old = VectorSearch(ix, spec, encode, representation_namespace=f"{spec}#repr-old")
        assert old.sync() > 0 and old.embedded() > 0
        namespace, _ = embed.embedding_namespace(spec, "deepinfra", "BAAI/bge-m3")
        changed = VectorSearch(ix, spec, encode, representation_namespace=namespace)
        assert changed.embedded() == 0
        # The passive service tile uses the same metadata check, rather than
        # loading an encoder merely to count vectors.
        assert not embed.representation_current(ix, spec)
        assert changed.sync() > 0 and changed.embedded() > 0
        assert embed.representation_current(ix, spec)
        marker = ix.conn.execute("SELECT value FROM meta WHERE key = ?",
                                 ("embedding-representation:api:deepinfra:BAAI/bge-m3",)).fetchone()
        assert marker[0] == namespace


@pytest.mark.parametrize(("provider", "model", "prefix", "dimension"), [
    ("deepinfra", "BAAI/bge-m3", "", 1024),
    ("deepinfra", "google/embeddinggemma-300m", "title: none | text: ", 768),
    ("local", "text-embedding-nomic-embed-text-v1.5", "search_document: ", 768),
])
def test_blocked_embedding_representation_keeps_source_correspondence(
        vault, monkeypatch, provider, model, prefix, dimension):
    pytest.importorskip("numpy")
    import numpy as np
    import zlib
    from resource_librarian import service_routes, service_adapters, usage_log
    from resource_librarian.embed import _api_encoder
    from resource_librarian.service_routes import ServiceRoute

    vault.set_setting("budget", "ceiling_usd", 1.0)
    route = None
    if provider == "local":
        route = ServiceRoute(
            "embeddings", "local", model, "local-nomic-test", "openai",
            "local-nomic-test-fingerprint", "http://local.test/v1", "LOCAL_EMBED_KEY")
        monkeypatch.setattr(service_routes, "run",
                            lambda _vault, _route, operation: operation())
        monkeypatch.setenv("LOCAL_EMBED_KEY", "offline-local-key")
    else:
        monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    if provider != "deepinfra" or model != "BAAI/bge-m3":
        # The representation path is exercised offline; this test does not
        # qualify the stale EmbeddingGemma live-price record.
        monkeypatch.setattr(
            service_adapters, "estimate_media_cost",
            lambda _binding, _params: 0.0 if provider == "local" else 0.00001)

    seen = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def terminal(request, timeout=0):
        body = json.loads(request.data)
        seen.append(body)
        data = []
        for index, value in enumerate(body["input"]):
            marker = (zlib.crc32(value.encode("utf-8")) % 97 + 1) / 100.0
            vector = [marker] + [1.0] * (dimension - 1)
            data.append({"index": index, "embedding": vector})
        usage = {"prompt_tokens": 8,
                 "estimated_cost_usd": 0.0 if provider == "local" else 0.00001}
        return Reply(json.dumps({"data": list(reversed(data)), "usage": usage}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    spec = f"api:{provider}:{model}"
    encoder = _api_encoder(provider, model, route=route, vault=vault)
    with Index(vault) as index:
        index.refresh()
        vectors = VectorSearch(index, spec, encoder)
        vectors.sync()  # settle synthetic bundled defaults before the two test sources
        seen.clear()
        reserve_before = sum(
            row.get("type") == "reserve" for row in usage_log._read_reservation_entries(vault))

        add_source(vault.root, "Alpha", "the previously charged alpha passage")
        index.refresh()
        assert vectors.sync() == 3
        alpha_rows = index.conn.execute(
            "SELECT c.heading, c.text, c.hash FROM chunk c JOIN note n ON n.path=c.path "
            "WHERE n.name='Alpha' ORDER BY c.hash"
        ).fetchall()
        alpha_inputs = [f"{row['heading']}\n{row['text']}" for row in alpha_rows]
        alpha_hashes = [row["hash"] for row in alpha_rows]
        index.conn.executemany(
            "DELETE FROM embedding WHERE hash=? AND model=?",
            [(chunk_hash, spec) for chunk_hash in alpha_hashes])
        index.conn.commit()

        add_source(vault.root, "Beta", "an unrelated beta passage with eligible input")
        index.refresh()
        beta_rows = index.conn.execute(
            "SELECT c.heading, c.text, c.hash FROM chunk c JOIN note n ON n.path=c.path "
            "WHERE n.name='Beta' ORDER BY c.hash"
        ).fetchall()
        beta_inputs = [f"{row['heading']}\n{row['text']}" for row in beta_rows]
        seen.clear()
        with pytest.raises(usage_log.ReservationAlreadyExists) as blocked:
            vectors.sync()
        assert blocked.value.blocked_inputs == tuple(alpha_inputs)
        assert len(blocked.value.blocked_input_indices) == len(alpha_inputs)
        for row, beta_input in zip(beta_rows, beta_inputs):
            stored = index.conn.execute(
                "SELECT vector, dim FROM embedding WHERE hash=? AND model=?",
                (row["hash"], spec)).fetchone()
            assert stored is not None and stored["dim"] == dimension
            rendered = prefix + beta_input
            marker = (zlib.crc32(rendered.encode("utf-8")) % 97 + 1) / 100.0
            expected = np.asarray([marker] + [1.0] * (dimension - 1), dtype="float32")
            expected /= np.linalg.norm(expected)
            assert np.allclose(
                np.frombuffer(stored["vector"], dtype="float32"), expected, atol=1e-6)

    assert [value for value in seen[0]["input"]] == [prefix + value for value in beta_inputs]
    reserve_after = sum(
        row.get("type") == "reserve" for row in usage_log._read_reservation_entries(vault))
    assert reserve_after - reserve_before == 2  # Alpha then unrelated Beta; blocked Alpha replay adds none


def test_embedding_sync_rejects_duplicate_provider_indexes_without_misassociation(vault, monkeypatch):
    pytest.importorskip("numpy")
    from resource_librarian import usage_log
    from resource_librarian.embed import _api_encoder, EmbeddingOutcomeUncertain

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    add_source(vault.root, "Alpha", "a synthetic input with several embedding sections")
    calls = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def terminal(request, timeout=0):
        count = len(json.loads(request.data)["input"])
        calls.append(count)
        return Reply(json.dumps({
            "data": [{"index": 0, "embedding": [0.5] * 1024} for _ in range(count)],
            "usage": {"prompt_tokens": 4, "estimated_cost_usd": 0.00001},
        }).encode())

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    spec = "api:deepinfra:BAAI/bge-m3"
    encoder = _api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)
    with Index(vault) as index:
        index.refresh()
        vectors = VectorSearch(index, spec, encoder)
        with pytest.raises(EmbeddingOutcomeUncertain) as uncertain:
            vectors.sync()
        assert uncertain.value.transition == "dispatch"
        assert index.conn.execute(
            "SELECT COUNT(*) FROM embedding WHERE model=?", (spec,)
        ).fetchone()[0] == 0

    assert calls == [64]  # first bounded hosted provider batch in the bundled synthetic vault
    entries = usage_log._read_reservation_entries(vault)
    reservation_ids = {row.get("id") for row in entries if row.get("type") == "reserve"}
    assert len(reservation_ids) == 1
    reservation_id = next(iter(reservation_ids))
    transitions = [row["type"] for row in entries if row.get("id") == reservation_id]
    assert transitions == ["reserve", "dispatch", "settle", "dispatch_finished"]
    settlement = next(row for row in entries
                     if row.get("id") == reservation_id and row.get("type") == "settle")
    assert settlement["outcome"] == "unknown"


@pytest.mark.parametrize(("hosted", "count", "expected_calls"), [
    (True, 63, [63]), (True, 64, [64]), (True, 65, [64, 1]),
    (False, 255, [255]), (False, 256, [256]), (False, 257, [256, 1]),
])
def test_embedding_sync_respects_bounded_batch_boundaries(
        vault, hosted, count, expected_calls):
    pytest.importorskip("numpy")
    import numpy as np

    calls = []

    def encode(texts):
        calls.append(len(texts))
        return np.ones((len(texts), 4), dtype="float32")

    spec = "api:offline:batch-boundary" if hosted else "hash:4"
    with Index(vault) as index:
        index.refresh()
        index.conn.execute("DELETE FROM chunk")
        index.conn.executemany(
            "INSERT INTO chunk(path, note, ordinal, heading, role, text, hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(f"Synthetic/{item}.md", f"Batch {item}", 0, "Passage", "claim",
              f"unique synthetic input {item}", f"{item + 1:024x}")
             for item in range(count)])
        index.conn.commit()
        vectors = VectorSearch(index, spec, encode)
        assert vectors.sync() == count
        assert calls == expected_calls
        assert index.conn.execute(
            "SELECT COUNT(*) FROM embedding WHERE model=?", (spec,)
        ).fetchone()[0] == count


def test_embedding_sync_keeps_completed_provider_batch_across_later_failure_and_restart(vault):
    pytest.importorskip("numpy")
    import numpy as np

    calls = []

    def encode(texts):
        calls.append(len(texts))
        assert not active_index.conn.in_transaction, "provider waits must not hold an index write transaction"
        if len(calls) == 2:
            raise RuntimeError("injected later provider transport failure")
        return np.ones((len(texts), 4), dtype="float32")

    spec = "api:offline:batch-restart"
    with Index(vault) as active_index:
        active_index.refresh()
        active_index.conn.execute("DELETE FROM chunk")
        active_index.conn.executemany(
            "INSERT INTO chunk(path, note, ordinal, heading, role, text, hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(f"Synthetic/{item}.md", f"Restart {item}", 0, "Passage", "claim",
              f"recovery input {item}", f"{item + 1:024x}") for item in range(65)])
        active_index.conn.commit()
        vectors = VectorSearch(active_index, spec, encode)
        with pytest.raises(RuntimeError, match="later provider transport failure"):
            vectors.sync()
        assert calls == [64, 1]
        assert active_index.conn.execute(
            "SELECT COUNT(*) FROM embedding WHERE model=?", (spec,)
        ).fetchone()[0] == 64

    with Index(vault) as restarted:
        recovered = VectorSearch(restarted, spec, encode)
        assert recovered.sync() == 1
        assert calls == [64, 1, 1]
        assert restarted.conn.execute(
            "SELECT COUNT(*) FROM embedding WHERE model=?", (spec,)
        ).fetchone()[0] == 65


def test_later_hosted_settlement_uncertainty_keeps_prior_paid_batch_and_blocks_replay(
        vault, monkeypatch):
    pytest.importorskip("numpy")
    from resource_librarian import usage_log
    from resource_librarian.embed import _api_encoder, EmbeddingOutcomeUncertain
    from resource_librarian.vault import Vault

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    provider_calls = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def terminal(request, timeout=0):
        body = json.loads(request.data)
        provider_calls.append(len(body["input"]))
        return Reply(json.dumps({
            "data": [{"index": i, "embedding": [float(i + 1)] + [1.0] * 1023}
                     for i in range(len(body["input"]))],
            "usage": {"prompt_tokens": len(body["input"]) * 8,
                      "estimated_cost_usd": 0.00001},
        }).encode())

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    real_settle = usage_log.settle_budget
    settlements = []

    def fail_second_settlement_sync(vault_arg, reservation_id, **kwargs):
        settlements.append(reservation_id)
        if len(settlements) == 2:
            real_fsync = usage_log.os.fsync
            failed = False

            def fail_once(fd):
                nonlocal failed
                if not failed:
                    failed = True
                    raise OSError("injected visible but unconfirmed second-batch settlement")
                return real_fsync(fd)

            with monkeypatch.context() as patch:
                patch.setattr(usage_log.os, "fsync", fail_once)
                return real_settle(vault_arg, reservation_id, **kwargs)
        return real_settle(vault_arg, reservation_id, **kwargs)

    monkeypatch.setattr(usage_log, "settle_budget", fail_second_settlement_sync)
    spec = "api:deepinfra:BAAI/bge-m3"
    encoder = _api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)
    with Index(vault) as index:
        index.refresh()
        index.conn.execute("DELETE FROM chunk")
        index.conn.executemany(
            "INSERT INTO chunk(path, note, ordinal, heading, role, text, hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(f"Synthetic/{item}.md", f"Paid {item}", 0, "Passage", "claim",
              f"actual fake provider input {item}", f"{item + 1:024x}")
             for item in range(65)])
        index.conn.commit()
        vectors = VectorSearch(index, spec, encoder)
        with pytest.raises(EmbeddingOutcomeUncertain) as uncertain:
            vectors.sync()
        assert uncertain.value.transition == "settle"
        assert uncertain.value.reservation_id == settlements[1]
        assert provider_calls == [64, 1]
        assert index.conn.execute(
            "SELECT COUNT(*) FROM embedding WHERE model=?", (spec,)
        ).fetchone()[0] == 64

    entries = usage_log._read_reservation_entries(vault)
    reserve_ids = [row["id"] for row in entries if row.get("type") == "reserve"]
    assert reserve_ids == settlements and len(set(reserve_ids)) == 2
    for reservation_id in reserve_ids:
        transitions = [row["type"] for row in entries if row.get("id") == reservation_id]
        assert transitions == ["reserve", "dispatch", "settle", "dispatch_finished"]

    replay_encoder = _api_encoder("deepinfra", "BAAI/bge-m3", vault=Vault(vault.root))
    with Index(Vault(vault.root)) as restarted:
        replay = VectorSearch(restarted, spec, replay_encoder)
        with pytest.raises(usage_log.ReservationAlreadyExists) as blocked:
            replay.sync()
        assert blocked.value.reservation_id == settlements[1]
        assert provider_calls == [64, 1]
        assert restarted.conn.execute(
            "SELECT COUNT(*) FROM embedding WHERE model=?", (spec,)
        ).fetchone()[0] == 64

    from resource_librarian.financial_recovery import list_recoveries, resolve
    from resource_librarian.registry import Context
    person = Context(tier="curate", vault=Vault(vault.root), extras={
        "caller": "cli", "caller_kind": "person", "authenticated_principal": "test-person"})
    recovery = next(row for row in list_recoveries(person)["reservations"]
                    if row["owner"] == "core" and row["reservation_id"] == settlements[1])
    assert recovery["operation_active"] is False
    resolution = resolve(
        person, "core", settlements[1], "charged",
        "The isolated terminal fixture confirms the second successful response was charged.",
        0.00001)
    assert resolution["reconciliation_recorded"] is True

    # Reconciliation alone cannot authorize another paid attempt. The existing direct-person
    # reconstruction scope creates the next attempt, keeping the original source and prior
    # 64 persisted vectors intact.
    with Index(Vault(vault.root)) as restarted:
        replay = VectorSearch(restarted, spec, replay_encoder)
        with pytest.raises(usage_log.ReservationAlreadyExists) as still_blocked:
            replay.sync()
        assert still_blocked.value.reservation_id == settlements[1]
        from resource_librarian.embed import person_authorized_reembedding
        with person_authorized_reembedding():
            assert replay.sync() == 1
        assert restarted.conn.execute(
            "SELECT COUNT(*) FROM embedding WHERE model=?", (spec,)
        ).fetchone()[0] == 65
    assert provider_calls == [64, 1, 1]
    entries = usage_log._read_reservation_entries(vault)
    new_reservations = [row for row in entries if row.get("type") == "reserve"]
    assert len(new_reservations) == 3
    assert len({row["id"] for row in new_reservations}) == 3
    assert sum(row.get("type") == "reconcile" and row.get("id") == settlements[1]
               and row.get("disposition") == "charged" for row in entries) == 1


def test_hosted_embedding_settlement_uncertainty_reaches_search_tool_without_lexical_fallback(
        vault, served, monkeypatch):
    pytest.importorskip("numpy")

    from resource_librarian import usage_log
    from resource_librarian.mcp_server import as_result
    from resource_librarian.registry import Context, REGISTRY
    from resource_librarian.role_routes import RoleRouteBinding
    from resource_librarian.vault import Vault

    app, client, _model = served
    spec = "api:deepinfra:BAAI/bge-m3"
    host = app.hosts.get("preset-deepinfra")
    binding = RoleRouteBinding(
        role="embeddings", host_id=host.id, model_id="BAAI/bge-m3", protocol=host.protocol,
        endpoint_fingerprint=host.endpoint_fingerprint, adapter_id="openai_embeddings_v1",
        evidence_kind="service_contract", source="explicit")
    app._serialized("test-embedding-route", lambda: app.role_routes.save(
        {**app.role_routes.raw(), "embeddings": binding}))
    assert embed.spec_for(vault) == spec
    add_source(vault.root, "Alpha", "existing synthetic hosted vector passage")
    vault.set_setting("budget", "ceiling_usd", 1.0)
    vault.set_setting("search", "vectors", spec)
    vault.set_setting("search", "vector_intents", ["donor"])
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    sent = []
    real_urlopen = urllib.request.urlopen

    def terminal(request, timeout=0):
        if request.full_url.startswith(client.base):
            return real_urlopen(request, timeout=timeout)
        body = json.loads(request.data)
        sent.append(body)
        payload = {
            "data": [{"index": i, "embedding": [0.01] * 1024}
                     for i, _ in enumerate(body["input"])],
            "usage": {"prompt_tokens": 12, "estimated_cost_usd": 0.00001},
            "request_id": f"offline-embedding-{len(sent)}",
        }
        return io.BytesIO(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    status, initial_index = client.post("/api/tool/index", {"arguments": {}})
    assert status == 200 and initial_index["vectors"]["embedded"] > 0
    initial_calls = len(sent)
    with Index(Vault(vault.root)) as fresh_index:
        rebuilt = VectorSearch.from_spec(fresh_index, spec)
        assert rebuilt.sync() == 0
    assert len(sent) == initial_calls, "fresh owners must reuse already stored derived vectors"

    add_source(vault.root, "Beta", "a new lexical passage whose vector needs paid sync")
    real_settle = usage_log.settle_budget
    settlement_faulted = False

    def settlement_reports_uncertainty(vault_arg, rid, **kwargs):
        nonlocal settlement_faulted
        real_fsync = usage_log.os.fsync

        def fail_settlement_sync(fd):
            nonlocal settlement_faulted
            if not settlement_faulted:
                settlement_faulted = True
                raise OSError("injected transition-specific settlement fsync failure")
            return real_fsync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(usage_log.os, "fsync", fail_settlement_sync)
            return real_settle(vault_arg, rid, **kwargs)

    monkeypatch.setattr(usage_log, "settle_budget", settlement_reports_uncertainty)
    status, result = client.post("/api/tool/search", {"arguments": {
        "query": "new lexical passage vector sync", "intent": "donor"}})
    assert status == 200
    rows_after_first_request = usage_log._read_reservation_entries(vault)
    repeated = REGISTRY.call(
        "search", {"query": "new lexical passage vector sync", "intent": "donor"},
        Context(tier="consult", vault=Vault(vault.root)))
    rows_after_repeated_request = usage_log._read_reservation_entries(vault)
    assert rows_after_repeated_request == rows_after_first_request
    add_source(vault.root, "Gamma", "another new lexical passage added during recovery")
    overlapping = REGISTRY.call(
        "search", {"query": "new lexical passage vector sync", "intent": "donor"},
        Context(tier="consult", vault=Vault(vault.root)))
    rows_after_overlapping = usage_log._read_reservation_entries(vault)

    assert len(sent) == initial_calls + 2  # one unresolved Beta request; unrelated Gamma is isolated
    assert result["error"] == "embedding_outcome_uncertain"
    assert result["effect_uncertain"] is True and result["retryable"] is False
    assert result["transition"] == "settle" and result["reservation_id"]
    assert "results" not in result
    rows = [row for row in usage_log._read_reservation_entries(vault)
            if row.get("id") == result["reservation_id"]]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert all(row["id"] == result["reservation_id"] for row in rows)
    assert rows[-2]["outcome"] == "charged"
    assert rows[-2]["actual_usd"] == pytest.approx(0.00001)
    delivered = as_result(result)
    assert delivered.is_error is True
    assert delivered.structured_content == result
    assert json.loads(delivered.content[0].text) == result
    assert len(sent) == initial_calls + 2, "unresolved embedding work must not be dispatched twice"
    assert repeated["error"] == "reservation_already_exists"
    assert repeated.get("reservation_id") == result["reservation_id"]
    assert repeated["effect_uncertain"] is True and repeated["retryable"] is False
    assert overlapping["error"] == "reservation_already_exists", overlapping
    assert overlapping["reservation_id"] == result["reservation_id"]
    assert overlapping["retryable"] is False
    assert len(sent) == initial_calls + 2
    assert usage_log._read_reservation_entries(vault) == rows_after_overlapping

    from resource_librarian.financial_recovery import resolve
    monkeypatch.setattr(usage_log, "settle_budget", real_settle)
    person = Context(tier="curate", vault=Vault(vault.root), extras={
        "caller": "cli", "caller_kind": "person", "authenticated_principal": "test-person"})
    decision = resolve(
        person, "core", result["reservation_id"], "charged",
        "Fake terminal returned a charged response; person explicitly confirms the cost.",
        0.00001)
    assert decision["reconciliation_recorded"] is True
    beta = vault.root / "Sources" / "repository" / "Beta.md"
    assert beta.exists(), "financial reconciliation must not remove the source document"
    add_source(vault.root, "Delta", "replacement lexical passage after authorized reconciliation")
    status, future = client.post("/api/tool/search", {"arguments": {
        "query": "replacement lexical passage after reconciliation", "intent": "donor"}})
    assert status == 200
    assert future["error"] == "reservation_already_exists"
    assert future["reservation_id"] == result["reservation_id"]
    assert future["retryable"] is False and "results" not in future
    assert beta.exists()
    # Delta is independently embedded even though Beta's charged history blocks an automatic retry.
    with Index(Vault(vault.root)) as recovered_index:
        delta_hash = recovered_index.conn.execute(
            "SELECT c.hash FROM chunk c JOIN note n ON n.path=c.path WHERE n.name='Delta' LIMIT 1"
        ).fetchone()[0]
        assert recovered_index.conn.execute(
            "SELECT 1 FROM embedding WHERE hash=? AND model=?", (delta_hash, spec)
        ).fetchone() is not None
    assert len(sent) == initial_calls + 3  # Beta uncertainty plus unrelated Gamma and Delta batches

    before_agent_attempt = len(sent)
    status, agent_attempt = client.post("/api/tool/embed_index", {
        "arguments": {}, "actor": {"kind": "agent", "name": "outside-agent"}})
    assert status == 200 and agent_attempt.get("refused") == "PERSON_CONFIRMS"
    assert len(sent) == before_agent_attempt

    from resource_librarian.registry import Context, REGISTRY
    macro_attempt = REGISTRY.call(
        "embed_index", {}, Context(tier="curate", vault=Vault(vault.root), extras={
            "caller_kind": "person", "macro_expansion_depth": 1}))
    assert macro_attempt.get("refused") == "PERSON_CONFIRMS"
    mcp_attempt = app.mcp_call("embed_index", {}, tier="contribute")
    assert mcp_attempt["result"].get("refused") == "TIER_REFUSED"
    assert len(sent) == before_agent_attempt

    status, explicit = client.post("/api/tool/embed_index", {"arguments": {}})
    assert status == 200 and "error" not in explicit
    assert explicit["embedded"] > 0
    assert beta.exists()
    assert len(sent) == initial_calls + 4  # one person-started new financial attempt for Beta
    with Index(Vault(vault.root)) as rebuilt_index:
        beta_hash = rebuilt_index.conn.execute(
            "SELECT c.hash FROM chunk c JOIN note n ON n.path=c.path WHERE n.name='Beta' LIMIT 1"
        ).fetchone()[0]
        assert rebuilt_index.conn.execute(
            "SELECT 1 FROM embedding WHERE hash=? AND model=?", (beta_hash, spec)
        ).fetchone() is not None

    # A successful historical charge does not authorize an automatic paid rebuild if its
    # derived vector is later absent. The same source remains available for a person-started
    # reconstruction through the existing embed_index owner.
    with Index(Vault(vault.root)) as missing_vector_index:
        alpha_hash = missing_vector_index.conn.execute(
            "SELECT c.hash FROM chunk c JOIN note n ON n.path=c.path "
            "WHERE n.name='Alpha' LIMIT 1"
        ).fetchone()[0]
        missing_vector_index.conn.execute(
            "DELETE FROM embedding WHERE hash=? AND model=?", (alpha_hash, spec))
        missing_vector_index.conn.commit()
    calls_before_blocked_rebuild = len(sent)
    status, blocked_rebuild = client.post("/api/tool/search", {"arguments": {
        "query": "Alpha original successful source passage", "intent": "donor"}})
    assert status == 200
    assert blocked_rebuild["error"] == "reservation_already_exists"
    assert blocked_rebuild["retryable"] is False and "results" not in blocked_rebuild
    assert len(sent) == calls_before_blocked_rebuild
    alpha = vault.root / "Sources" / "repository" / "Alpha.md"
    assert alpha.exists()

    status, rebuilt_by_person = client.post("/api/tool/embed_index", {"arguments": {}})
    assert status == 200 and "error" not in rebuilt_by_person
    assert rebuilt_by_person["embedded"] > 0
    assert len(sent) == calls_before_blocked_rebuild + 1
    assert alpha.exists()
    with Index(Vault(vault.root)) as verified_rebuild:
        assert verified_rebuild.conn.execute(
            "SELECT 1 FROM embedding WHERE hash=? AND model=?", (alpha_hash, spec)
        ).fetchone() is not None


def test_hosted_embedding_propagates_uncertain_settlement_without_retry(vault, monkeypatch):
    from resource_librarian import usage_log

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    sent = []

    def terminal(request, timeout=0):
        body = json.loads(request.data)
        sent.append(body)
        vectors = [[0.01] * 1024 for _ in body["input"]]
        payload = {"data": [{"index": i, "embedding": vector}
                            for i, vector in enumerate(vectors)],
                   "usage": {"prompt_tokens": 12, "estimated_cost_usd": 0.00001},
                   "request_id": "offline-embedding-response"}
        return io.BytesIO(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    encoder = embed._api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)
    real_settle = usage_log.settle_budget

    def settlement_reports_uncertainty(vault_arg, rid, **kwargs):
        real_fsync = usage_log.os.fsync
        failed = False

        def fail_settlement_sync(fd):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("injected embedding settlement fsync failure")
            return real_fsync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(usage_log.os, "fsync", fail_settlement_sync)
            return real_settle(vault_arg, rid, **kwargs)

    monkeypatch.setattr(usage_log, "settle_budget", settlement_reports_uncertainty)
    with pytest.raises(embed.EmbeddingOutcomeUncertain) as uncertain:
        encoder(["a synthetic passage whose cost settlement is uncertain"])

    rows = usage_log._read_reservation_entries(vault)
    assert len(sent) == 1
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert all(row["id"] == uncertain.value.reservation_id for row in rows[-4:])
    assert rows[-2]["outcome"] == "charged"
    assert rows[-2]["actual_usd"] == pytest.approx(0.00001)
    assert uncertain.value.transition == "settle"


@pytest.mark.parametrize("reported_usage", [
    None,
    "malformed usage object",
    {},
    {"estimated_cost_usd": None},
    {"estimated_cost_usd": True},
    {"estimated_cost_usd": -0.1},
    {"estimated_cost_usd": float("nan")},
    {"estimated_cost_usd": float("inf")},
    {"estimated_cost_usd": 10 ** 400},
])
def test_hosted_embedding_malformed_cost_keeps_liability_for_person_reconciliation(
        vault, monkeypatch, reported_usage):
    pytest.importorskip("numpy")

    from resource_librarian import usage_log
    from resource_librarian.financial_recovery import list_recoveries, resolve
    from resource_librarian.registry import Context
    from resource_librarian.vault import Vault

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    calls = []

    def terminal(request, timeout=0):
        calls.append(request.data)
        body = json.loads(request.data)
        payload = {
            "data": [{"index": i, "embedding": [0.01] * 1024}
                     for i, _ in enumerate(body["input"])],
        }
        if reported_usage is not None:
            payload["usage"] = reported_usage
        return io.BytesIO(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    encoder = embed._api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)

    with pytest.raises(embed.EmbeddingOutcomeUncertain) as uncertain:
        encoder(["one completed fake embedding with an unusable cost receipt"])

    assert uncertain.value.transition == "settle"
    assert uncertain.value.effect_uncertain is True and uncertain.value.retryable is False
    assert len(calls) == 1
    rows = [row for row in usage_log._read_reservation_entries(vault)
            if row.get("id") == uncertain.value.reservation_id]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    reserve, settle = rows[0], rows[2]
    assert settle["outcome"] == "unknown"
    assert settle["liability_usd"] == reserve["amount"] > 0
    assert "actual_usd" not in settle and not settle.get("accounted_actual")

    person = Context(tier="curate", vault=Vault(vault.root),
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})
    unresolved = next(row for row in list_recoveries(person)["reservations"]
                      if row["owner"] == "core"
                      and row["reservation_id"] == uncertain.value.reservation_id)
    assert unresolved["state"] == "unknown" and unresolved["operation_active"] is False
    assert unresolved["estimate_usd"] == reserve["amount"]
    resolution = resolve(person, "core", uncertain.value.reservation_id, "charged",
                         "Offline terminal fixture confirms the returned fake request was charged.",
                         0.00002)
    assert resolution["reconciliation_recorded"] is True
    assert len(calls) == 1
    final = next(row for row in list_recoveries(person)["reservations"]
                 if row["owner"] == "core"
                 and row["reservation_id"] == uncertain.value.reservation_id)
    assert final["state"] == "reconciled_charged" and final["operation_active"] is False


def test_hosted_embedding_lost_response_is_typed_and_does_not_fall_back(vault, monkeypatch):
    pytest.importorskip("numpy")

    from resource_librarian import usage_log

    add_source(vault.root, "Alpha", "a synthetic passage for a hosted embedding")
    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    sent = []

    def lose_response(request, timeout=0):
        sent.append(request.data)
        raise urllib.error.URLError("connection closed after dispatch")

    monkeypatch.setattr(urllib.request, "urlopen", lose_response)
    with Index(vault) as index:
        index.refresh()
        encoder = embed._api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)
        vectors = VectorSearch(index, "api:deepinfra:BAAI/bge-m3", encoder)

        with pytest.raises(embed.EmbeddingOutcomeUncertain) as uncertain:
            vectors.sync()

        exc = uncertain.value
        assert len(sent) == 1
        assert exc.reservation_id
        assert exc.transition == "dispatch"
        assert exc.effect_uncertain is True
        assert exc.retryable is False
        rows = [row for row in usage_log._read_reservation_entries(vault)
                if row.get("id") == exc.reservation_id]
        assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
        assert rows[-2]["outcome"] == "unknown"
        assert rows[-2]["liability_usd"] == pytest.approx(rows[0]["amount"])


def test_embedding_person_recovery_waits_for_terminal_transport(vault, monkeypatch):
    from resource_librarian import usage_log
    from resource_librarian.financial_recovery import list_recoveries, resolve
    from resource_librarian.registry import Context

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    entered, finish = threading.Event(), threading.Event()

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def terminal(request, timeout=0):
        entered.set()
        assert finish.wait(5)
        body = json.loads(request.data)
        return Reply(json.dumps({
            "data": [{"index": index, "embedding": [0.01] * 1024}
                     for index, _ in enumerate(body["input"])],
            "usage": {"prompt_tokens": 5, "estimated_cost_usd": 0.00001},
            "request_id": "offline-embedding",
        }).encode())

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    encoder = embed._api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)
    outputs, errors = [], []

    def run():
        try:
            outputs.extend(encoder(["a synthetic paid embedding"])[0])
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    assert entered.wait(5)
    rid = next(row["id"] for row in reversed(usage_log._read_reservation_entries(vault))
               if row.get("type") == "reserve")
    person = Context(tier="curate", vault=vault,
                     extras={"caller": "cli", "caller_kind": "person",
                             "authenticated_principal": "test-person"})
    active = next(row for row in list_recoveries(person)["reservations"]
                  if row["owner"] == "core" and row["reservation_id"] == rid)
    assert active["operation_active"] is True and active["state"] == "active"
    with pytest.raises(usage_log.ReservationTransitionConflict, match="active"):
        resolve(person, "core", rid, "not_sent", "The fake embedding request is still running.")

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and not errors and len(outputs) == 1024
    completed = next(row for row in list_recoveries(person)["reservations"]
                     if row["owner"] == "core" and row["reservation_id"] == rid)
    assert completed["operation_active"] is False and completed["state"] == "charged"


@pytest.mark.parametrize("fail_duplicate_confirmation", [False, True])
def test_embedding_rejected_dispatch_claim_does_not_release_original_owner(
        vault, monkeypatch, fail_duplicate_confirmation):
    from resource_librarian import usage_log

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    real_reserve = usage_log.reserve_budget
    reservation_lock = threading.Lock()
    shared = []

    def reuse_reservation(*args, **kwargs):
        with reservation_lock:
            if not shared:
                shared.append(real_reserve(*args, **kwargs))
            return dict(shared[0])

    monkeypatch.setattr(usage_log, "reserve_budget", reuse_reservation)
    entered, finish = threading.Event(), threading.Event()
    provider_calls, results, errors = [], [], []

    def terminal(request, timeout=0):
        provider_calls.append(1)
        if len(provider_calls) == 1:
            entered.set()
            assert finish.wait(5)
        body = json.loads(request.data)
        return io.BytesIO(json.dumps({
            "data": [{"index": i, "embedding": [0.01] * 1024}
                     for i, _ in enumerate(body["input"])],
            "usage": {"estimated_cost_usd": 0.00001},
        }).encode())

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    encoder = embed._api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)

    def original_owner():
        try:
            results.extend(encoder(["original paid embedding"])[0])
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=original_owner)
    worker.start()
    assert entered.wait(5)
    rid = shared[0]["id"]

    duplicate_error = None
    if fail_duplicate_confirmation:
        real_fsync = usage_log.os.fsync
        failed = False

        def fail_once(fd):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("injected existing-dispatch confirmation failure")
            return real_fsync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(usage_log.os, "fsync", fail_once)
            try:
                encoder(["duplicate claimant"])
            except BaseException as exc:
                duplicate_error = exc
    else:
        try:
            encoder(["duplicate claimant"])
        except BaseException as exc:
            duplicate_error = exc
    expected_error = (embed.EmbeddingOutcomeUncertain if fail_duplicate_confirmation
                      else usage_log.DispatchAlreadyClaimed)
    assert isinstance(duplicate_error, expected_error), duplicate_error
    if fail_duplicate_confirmation:
        assert duplicate_error.reservation_id == rid
        assert duplicate_error.transition == "dispatch_claim"
        assert isinstance(duplicate_error.__cause__, usage_log.ReservationDurabilityUncertain)
    rows = [row for row in usage_log._read_reservation_entries(vault) if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch"]
    assert provider_calls == [1]
    from resource_librarian.operation_liveness import dispatch_is_active
    assert dispatch_is_active(rows, usage_log.vault_spend_key(vault), rid) is True

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and not errors and len(results) == 1024
    rows = [row for row in usage_log._read_reservation_entries(vault) if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[-2]["outcome"] == "charged"
    assert sum(row["type"] == "release" for row in rows) == 0
    assert sum(row["type"] == "settle" for row in rows) == 1


@pytest.mark.parametrize("failure_point", ["initial_ledger_read", "history_read", "lock_acquisition"])
def test_embedding_uncertain_claim_acquisition_cannot_cleanup_an_existing_owner(
        vault, monkeypatch, failure_point):
    import contextlib
    from resource_librarian import usage_log
    from resource_librarian.operation_liveness import dispatch_is_active

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    real_reserve = usage_log.reserve_budget
    shared = []

    def reuse_reservation(*args, **kwargs):
        if not shared:
            shared.append(real_reserve(*args, **kwargs))
        return dict(shared[0])

    monkeypatch.setattr(usage_log, "reserve_budget", reuse_reservation)
    entered, finish = threading.Event(), threading.Event()
    provider_calls, results, errors = [], [], []

    def terminal(request, timeout=0):
        provider_calls.append(1)
        if len(provider_calls) == 1:
            entered.set()
            assert finish.wait(5)
        body = json.loads(request.data)
        return io.BytesIO(json.dumps({
            "data": [{"index": i, "embedding": [0.01] * 1024}
                     for i, _ in enumerate(body["input"])],
            "usage": {"estimated_cost_usd": 0.00001},
        }).encode())

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    encoder = embed._api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)

    def original_owner():
        try:
            results.extend(encoder(["original active paid embedding"])[0])
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=original_owner)
    worker.start()
    assert entered.wait(5)
    rid = shared[0]["id"]
    real_read = usage_log._read_reservation_entries
    real_spend_lock = usage_log._spend_lock
    faulted = False

    if failure_point in {"initial_ledger_read", "history_read"}:
        read_number = 1 if failure_point == "initial_ledger_read" else 2
        reads = 0

        def fail_claim_read(vault_arg):
            nonlocal reads, faulted
            reads += 1
            if reads == read_number:
                faulted = True
                raise OSError(f"injected {failure_point} failure")
            return real_read(vault_arg)

        patcher = ("_read_reservation_entries", fail_claim_read)
    else:
        @contextlib.contextmanager
        def fail_claim_lock(vault_arg):
            nonlocal faulted
            if not faulted:
                faulted = True
                raise OSError("injected dispatch ownership lock acquisition failure")
            with real_spend_lock(vault_arg):
                yield

        patcher = ("_spend_lock", fail_claim_lock)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(usage_log, *patcher)
            try:
                encoder(["competing claimant for the active reservation"])
            except BaseException as exc:
                duplicate_error = exc
            else:
                duplicate_error = None
    finally:
        assert faulted

    assert isinstance(duplicate_error, embed.EmbeddingOutcomeUncertain), duplicate_error
    assert duplicate_error.reservation_id == rid
    assert duplicate_error.transition == "dispatch_claim"
    assert isinstance(duplicate_error.__cause__, OSError)
    rows = [row for row in usage_log._read_reservation_entries(vault) if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch"]
    assert provider_calls == [1]
    assert dispatch_is_active(rows, usage_log.vault_spend_key(vault), rid) is True
    assert usage_log.dispatch_claim_not_acquired(duplicate_error.__cause__) is True

    finish.set()
    worker.join(5)
    assert not worker.is_alive() and not errors and len(results) == 1024
    rows = [row for row in usage_log._read_reservation_entries(vault) if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[-2]["outcome"] == "charged"
    assert sum(row["type"] == "release" for row in rows) == 0


@pytest.mark.parametrize("failure_kind", ["incomplete_read", "reset", "interpretation"])
def test_unexpected_embedding_provider_exits_are_typed_and_recoverable(vault, monkeypatch, failure_kind):
    import http.client
    from resource_librarian import usage_log

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    calls = []

    def terminal(_request, timeout=0):
        calls.append(1)
        if failure_kind == "incomplete_read":
            raise http.client.IncompleteRead(b"partial", 10)
        if failure_kind == "reset":
            raise ConnectionResetError("fake terminal reset after dispatch")
        raise RuntimeError("fake response interpretation failure")

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    encoder = embed._api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)
    with pytest.raises(embed.EmbeddingOutcomeUncertain) as uncertain:
        encoder(["synthetic paid embedding"])
    assert len(calls) == 1
    rid = uncertain.value.reservation_id
    rows = [row for row in usage_log._read_reservation_entries(vault) if row.get("id") == rid]
    assert [row["type"] for row in rows] == ["reserve", "dispatch", "settle", "dispatch_finished"]
    assert rows[-2]["outcome"] == "unknown"
    assert rows[-2]["liability_usd"] == pytest.approx(rows[0]["amount"])


def test_embedding_service_test_preserves_typed_uncertainty_for_http_consumer(served, monkeypatch):
    pytest.importorskip("numpy")

    from resource_librarian import usage_log

    _app, client, _ = served
    monkeypatch.setattr(embed, "spec_for", lambda _vault: "api:deepinfra:BAAI/bge-m3")
    failure = [embed.EmbeddingOutcomeUncertain("reservation-embedding", "dispatch")]

    def encoders(*_args, **_kwargs):
        def fail(_texts):
            raise failure[0]
        return "namespace", fail, fail, {}

    monkeypatch.setattr(embed, "load_embedding_encoders", encoders)
    status, body = client.post("/api/services/test", {"slot": "embeddings"})

    assert status == 200
    assert body == {
        "ok": False,
        "error": "embedding_outcome_uncertain",
        "effect_uncertain": True,
        "reservation_id": "reservation-embedding",
        "transition": "dispatch",
        "retryable": False,
    }

    failure[0] = usage_log.ReservationDurabilityUncertain("reservation-ledger", "settle")
    status, body = client.post("/api/services/test", {"slot": "embeddings"})
    assert status == 200
    assert body == {
        "ok": False,
        "error": "reservation_durability_uncertain",
        "effect_uncertain": True,
        "reservation_id": "reservation-ledger",
        "transition": "settle",
        "retryable": False,
    }


def test_embedding_retries_same_document_after_person_confirms_not_sent(vault, monkeypatch):
    from resource_librarian import usage_log
    from resource_librarian.financial_recovery import resolve
    from resource_librarian.registry import Context
    from resource_librarian.vault import Vault

    vault.set_setting("budget", "ceiling_usd", 1.0)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    calls = []

    def terminal(request, timeout=0):
        calls.append(request.data)
        if len(calls) == 1:
            raise urllib.error.URLError("offline terminal confirms no request was accepted")
        body = json.loads(request.data)
        return io.BytesIO(json.dumps({
            "data": [{"index": i, "embedding": [0.01] * 1024}
                     for i, _ in enumerate(body["input"])],
            "usage": {"estimated_cost_usd": 0.00001},
        }).encode())

    monkeypatch.setattr(urllib.request, "urlopen", terminal)
    encoder = embed._api_encoder("deepinfra", "BAAI/bge-m3", vault=vault)
    text = "a synthetic document retained after confirmed no-charge recovery"
    with pytest.raises(embed.EmbeddingOutcomeUncertain) as uncertain:
        encoder([text])

    person = Context(tier="curate", vault=Vault(vault.root), extras={
        "caller": "cli", "caller_kind": "person", "authenticated_principal": "test-person"})
    decision = resolve(person, "core", uncertain.value.reservation_id, "not_sent",
                       "Offline terminal evidence confirms the request was never accepted.")
    assert decision["reconciliation_recorded"] is True

    vectors = encoder([text])
    assert len(vectors) == 1 and len(vectors[0]) == 1024
    assert len(calls) == 2
    rows = usage_log._read_reservation_entries(vault)
    reservations = [row for row in rows if row.get("type") == "reserve"]
    assert len(reservations) == 2
    assert reservations[0]["id"] != reservations[1]["id"]
    assert sum(row.get("type") == "reconcile" and row.get("disposition") == "not_sent"
               for row in rows) == 1


@pytest.mark.parametrize("failure_kind", ["ledger_read", "history_read", "ownership_lock",
                                           "visible_unconfirmed_claim"])
def test_registry_preserves_embedding_dispatch_claim_acquisition_uncertainty(
        vault, monkeypatch, failure_kind):
    import contextlib

    from resource_librarian import usage_log
    from resource_librarian.registry import Context, REGISTRY

    pytest.importorskip("numpy")
    add_source(vault.root, "Alpha", "an initial synthetic hosted vector")
    vault.set_setting("budget", "ceiling_usd", 1.0)
    vault.set_setting("search", "vectors", "api:deepinfra:BAAI/bge-m3")
    vault.set_setting("search", "vector_intents", ["donor"])
    monkeypatch.setenv("DEEPINFRA_API_KEY", "offline-test-key")
    provider_calls = []

    def seed_vector(request, timeout=0):
        body = json.loads(request.data)
        return io.BytesIO(json.dumps({
            "data": [{"index": i, "embedding": [0.01] * 1024}
                     for i, _ in enumerate(body["input"])],
            "usage": {"estimated_cost_usd": 0.00001},
        }).encode())

    monkeypatch.setattr(urllib.request, "urlopen", seed_vector)
    REGISTRY.call("embed_index", {}, Context(
        tier="curate", vault=vault,
        extras={"caller": "test-person", "caller_kind": "person"}))
    add_source(vault.root, "Beta", "a local passage requiring a hosted vector")

    def must_not_dispatch(request, timeout=0):
        provider_calls.append(request.data)
        raise AssertionError("dispatch must not run after uncertain claim acquisition")

    monkeypatch.setattr(urllib.request, "urlopen", must_not_dispatch)

    real_reserve = usage_log.reserve_budget
    armed = False

    def reserve_then_arm(*args, **kwargs):
        nonlocal armed
        result = real_reserve(*args, **kwargs)
        armed = True
        return result

    monkeypatch.setattr(usage_log, "reserve_budget", reserve_then_arm)
    faulted = False

    if failure_kind == "ledger_read":
        real = usage_log._read_reservation_entries

        def fail_claim_ledger_read(vault_arg):
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected claim ledger read failure")
            return real(vault_arg)

        monkeypatch.setattr(usage_log, "_read_reservation_entries", fail_claim_ledger_read)
    elif failure_kind == "history_read":
        real = usage_log._reservation_history

        def fail_claim_history_read(vault_arg, rid):
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected claim history read failure")
            return real(vault_arg, rid)

        monkeypatch.setattr(usage_log, "_reservation_history", fail_claim_history_read)
    elif failure_kind == "ownership_lock":
        real = usage_log._spend_lock

        @contextlib.contextmanager
        def fail_claim_lock(vault_arg):
            nonlocal faulted
            if armed and not faulted:
                faulted = True
                raise OSError("injected claim ownership lock failure")
            with real(vault_arg):
                yield

        monkeypatch.setattr(usage_log, "_spend_lock", fail_claim_lock)
    else:
        real = usage_log._append_reservation_unlocked

        def append_then_fail_dispatch(vault_arg, entry):
            nonlocal faulted
            result = real(vault_arg, entry)
            if armed and entry.get("type") == "dispatch" and not faulted:
                faulted = True
                raise OSError("injected visible but unconfirmed dispatch claim")
            return result

        monkeypatch.setattr(usage_log, "_append_reservation_unlocked", append_then_fail_dispatch)

    result = REGISTRY.call("search", {"query": "hosted vector passage", "intent": "donor"},
                           Context(tier="consult", vault=vault))

    assert faulted
    assert result["error"] == "embedding_outcome_uncertain"
    assert result["transition"] == "dispatch_claim"
    assert result["effect_uncertain"] is True and result["retryable"] is False
    assert result["reservation_id"]
    assert "Reconcile" in result["detail"]
    assert "results" not in result
    assert provider_calls == []
    rows = [row for row in usage_log._read_reservation_entries(vault)
            if row.get("id") == result["reservation_id"]]
    assert rows[0]["type"] == "reserve"
    assert all(row["type"] not in {"settle", "release", "dispatch_finished"} for row in rows)
    if failure_kind == "visible_unconfirmed_claim":
        assert [row["type"] for row in rows] == ["reserve", "dispatch"]
    else:
        assert [row["type"] for row in rows] == ["reserve"]
