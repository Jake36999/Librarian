"""Sustained concurrent traffic, off-worker refresh, and latency/recall tests (FND-12, FND-32)."""
from __future__ import annotations

import concurrent.futures
import threading
import time

from resource_librarian.index import Index, IndexService
from resource_librarian.init import init
from resource_librarian.search import Engine, search
from resource_librarian.vault import Vault

from conftest import add_source


def _build_corpus(tmp_path, count: int) -> Vault:
    root = tmp_path / f"vault-{count}"
    init(root)
    vault = Vault(root)
    for i in range(count):
        add_source(
            root,
            f"source {i:04d}",
            f"A deterministic benchmark summary about token {i % 17} and vector routing for item {i}.",
            f"Covers retrieval latency, incremental indexing, and FTS recall for record {i}.",
        )
    return vault


def test_refresh_scan_runs_off_worker_so_readers_do_not_stall(tmp_path, monkeypatch) -> None:
    vault = _build_corpus(tmp_path, 40)
    service = IndexService(vault)
    try:
        service.refresh()
        entered_scan = threading.Event()
        release_scan = threading.Event()
        orig_paths = Index._index_paths

        def slow_paths(self):
            entered_scan.set()
            release_scan.wait(timeout=5.0)
            return orig_paths(self)

        monkeypatch.setattr(Index, "_index_paths", slow_paths)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            refresh_fut = pool.submit(service.refresh)
            assert entered_scan.wait(timeout=2.0)
            t0 = time.perf_counter()
            stats = service.stats()
            read_elapsed = time.perf_counter() - t0
            assert stats["notes"] >= 40
            assert read_elapsed < 1.0, f"stats() stalled behind off-worker scan: {read_elapsed:.3f}s"
            release_scan.set()
            report = refresh_fut.result(timeout=10.0)
            assert report.upserted == [] and report.removed == []
    finally:
        service.close()


def test_six_worker_30_round_sustained_traffic_under_bound(tmp_path) -> None:
    vault = _build_corpus(tmp_path, 250)
    service = IndexService(vault)
    errors: list[str] = []
    reader_latencies: list[float] = []
    lock = threading.Lock()
    try:
        service.refresh()
        started = time.perf_counter()

        def worker(wid: int) -> None:
            for r in range(30):
                try:
                    if wid == 0 and r % 5 == 0:
                        service.refresh()
                    elif wid == 1 and r % 6 == 0:
                        p = vault.root / "Inbox" / f"live-{r}.md"
                        p.write_text(f"# Live Note {r}\n\nSustained traffic body {r}.\n", encoding="utf-8")
                        service.run(lambda idx, target=p: idx.upsert(target))
                    else:
                        t0 = time.perf_counter()
                        res = service.run(
                            lambda idx: search(
                                Engine(idx, idx.vault.config().get("heuristics") or {}),
                                "incremental indexing vector routing",
                            )
                        )
                        assert len(res.results) > 0
                        service.stats()
                        dt = time.perf_counter() - t0
                        with lock:
                            reader_latencies.append(dt)
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"w{wid}/r{r}: {type(exc).__name__}: {exc}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(worker, range(6)))

        total_elapsed = time.perf_counter() - started
        assert not errors, errors[:5]
        assert total_elapsed < 120.0, f"6-worker 30-round sustained traffic took {total_elapsed:.2f}s"
        reader_latencies.sort()
        p95 = reader_latencies[int(0.95 * (len(reader_latencies) - 1))]
        assert p95 < 2.0, f"reader p95 latency {p95:.3f}s exceeded 2s"
    finally:
        service.close()


def test_search_latency_and_recall_1x_and_2x_scale(tmp_path) -> None:
    for scale in (200, 400):
        vault = _build_corpus(tmp_path / f"s{scale}", scale)
        with Index(vault) as idx:
            idx.refresh()
        # Cold search (fresh Index + Engine connection)
        t_cold = time.perf_counter()
        with Index(vault) as idx_cold:
            eng_cold = Engine(idx_cold, vault.config().get("heuristics") or {})
            hits_cold = search(eng_cold, "vector routing record 0042" if scale == 200 else "vector routing record 0399")
        cold_s = time.perf_counter() - t_cold
        # Warm search
        with Index(vault) as idx_warm:
            eng_warm = Engine(idx_warm, vault.config().get("heuristics") or {})
            _ = search(eng_warm, "vector routing")
            t_warm = time.perf_counter()
            hits_warm = search(eng_warm, "incremental indexing")
            warm_s = time.perf_counter() - t_warm
        assert cold_s < 8.0, f"scale={scale} cold search {cold_s:.2f}s >= 8s"
        assert warm_s < 3.0, f"scale={scale} warm search {warm_s:.2f}s >= 3s"
        assert len(hits_warm.results) > 0
        assert len(hits_cold.results) > 0
