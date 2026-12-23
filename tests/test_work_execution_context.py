from resource_librarian.work_execution import _sources_for_worker


def test_worker_context_deduplicates_identical_source_bytes():
    context = {"sources": [{
        "arguments": {"path": "src/example.py"},
        "original_sha256": "same-digest",
        "text": "value = 1\n",
    }]}
    selected = {"src/example.py": {
        "base_sha256": "same-digest",
        "text": "value = 1\n",
    }}

    source = _sources_for_worker(context, selected)[0]

    assert "text" not in source
    assert source["original_sha256"] == "same-digest"


def test_worker_context_keeps_dirty_source_when_base_hash_differs():
    dirty_text = "value = 2  # uncommitted\n"
    context = {"sources": [{
        "arguments": {"path": "src/example.py"},
        "original_sha256": "dirty-digest",
        "dirty": True,
        "text": dirty_text,
    }]}
    selected = {"src/example.py": {
        "base_sha256": "committed-digest",
        "text": "value = 1\n",
    }}

    source = _sources_for_worker(context, selected)[0]

    assert source["text"] == dirty_text
    assert source["dirty"] is True
    assert source["original_sha256"] == "dirty-digest"


def test_worker_context_keeps_source_when_hash_provenance_is_missing():
    context = {"sources": [{
        "arguments": {"path": "src/example.py"},
        "text": "source without a content hash\n",
    }]}
    selected = {"src/example.py": {
        "base_sha256": "committed-digest",
        "text": "different committed version\n",
    }}

    source = _sources_for_worker(context, selected)[0]

    assert source["text"] == "source without a content hash\n"
