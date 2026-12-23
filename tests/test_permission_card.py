"""The chat's permission card shows what a write will do (F-B4-12): a write after
reading graph content carries a publication-review preview with no path or diff, and the card
showed that empty preview in place of the arguments."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_only_a_preview_with_a_path_or_diff_replaces_the_arguments():
    chat = (ROOT / "ui/src/chat.ts").read_text(encoding="utf-8")
    assert "const changed = preview && (preview.path || preview.diff) ? preview : null;" in chat
    assert "const argLines = !changed && event.tool" in chat
    assert "preview?.publication_review" in chat


def test_the_shipped_bundle_has_the_fix():
    bundle = (ROOT / "src/resource_librarian/ui/app.js").read_text(encoding="utf-8")
    assert "publication_review" in bundle and "preview.path || preview.diff" in bundle
