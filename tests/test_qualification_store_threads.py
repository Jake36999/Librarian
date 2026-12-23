"""QualificationStore is shared by every Clerk worker thread (D1, 2026-12-03).

The first model call of a batch failed with "clerk profile cannot use this route:
dictionary changed size during iteration". The profile guard reads qualification evidence on every
call (``QualificationStore.get`` reloads the shared file, inserting another Core's runs into
``runs``) while another worker thread iterates ``runs``. Nothing serialised the two.

The race is rare by chance, so the test makes it deterministic: ``runs`` pauses its live iteration
after the first item so that a second thread can reload the file into it, exactly what the
unlocked store allowed.
"""
from __future__ import annotations

import threading

from resource_librarian.hosts import QualificationStore


def _record(store: QualificationStore, n: int) -> None:
    store.record(host_id="deepinfra", model_id="m", role="clerk", level="L1", outcome="pass",
                 compatibility_fingerprint="c", behavior_fingerprint="b", scenario=f"s{n}")


class _PausingRuns(dict):
    """A dict whose ``values()`` iteration stops once, after its first item, until released."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.iterating = threading.Event()
        self.release = threading.Event()
        self.armed = False

    def values(self):
        live = iter(dict.values(self))
        armed, self.armed = self.armed, False

        def walk():
            for index, item in enumerate(live):
                yield item
                if armed and index == 0:
                    self.iterating.set()
                    self.release.wait(1.0)      # a locked store keeps the loader out this long

        return walk()


def test_reload_cannot_change_runs_under_an_iterating_thread(tmp_path):
    path = tmp_path / "model-evaluations.json"
    reader = QualificationStore(path)               # this Core
    writer = QualificationStore(path)               # another Core recording to the shared file
    for n in range(5):
        _record(reader, n)
    reader.runs = _PausingRuns(reader.runs)
    for n in range(100, 105):
        _record(writer, n)                          # the reader's next ``get`` will load these

    errors: list[BaseException] = []

    def iterate() -> None:
        try:
            reader.runs.armed = True
            reader.runs_for("deepinfra", "m", "clerk")
        except BaseException as exc:                # noqa: BLE001 - any exception is the bug
            errors.append(exc)

    def reload() -> None:
        try:
            reader.runs.iterating.wait(5.0)
            reader.get("deepinfra", "m", "clerk")  # inserts the other Core's runs
        except BaseException as exc:                # noqa: BLE001
            errors.append(exc)
        finally:
            reader.runs.release.set()

    threads = [threading.Thread(target=iterate), threading.Thread(target=reload)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, repr(errors[0])
    assert len(reader.runs_for("deepinfra", "m", "clerk")) == 10
