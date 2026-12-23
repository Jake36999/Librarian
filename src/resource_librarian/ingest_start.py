"""Starting an ingest as a conversation with the Lead.

The paperclip's "ingest-folder" used to run the pipeline on one folder at once. Now it opens a turn in which
the Lead first talks the ingest through with the person: what is in the folder, what to pay attention to, what
is external research. That is guidance in the Lead's prompt, not a decision gate: a person with nothing to add
says so and the Lead goes ahead. The pipeline, its permissions and the person-only steps (approving sources
into the batch and starting it) are unchanged.
"""
from __future__ import annotations

from pathlib import PurePath


def ingest_request(path: str, notes: str = "") -> tuple[str, str]:
    """(the message the Lead receives, the short line the transcript shows)."""
    folder = str(path or "").strip().replace("\\", "/").rstrip("/")
    if not folder:
        raise ValueError("choose the folder to ingest")
    name = PurePath(folder).name or folder
    notes = (notes or "").strip()[:2000]
    text = (
        f"The person wants the folder `{folder}` brought into the library, and wants to set the ingest up with "
        "you first. This is a conversation, not a form, and not a gate.\n"
        "1. Look before you ask: `folder_overview` / `folder_survey` and `list_files` show what is there without "
        "reading file contents. Do not open a research session or a brief for this.\n"
        f"2. In one short message, say what you found in `{name}` (kinds of files, how it seems organised) and ask "
        "whether there is anything you should consider: what the work is and what it is for, what to prioritise "
        "or leave out, any subfolder that holds external research (third-party material), and anything sensitive. "
        "If they say there is nothing to add, go ahead.\n"
        "3. From what they say, propose an ordered ingest sequence, and say how you would treat each part.\n"
        f"4. When they agree, run `run_pipeline(name=\"ingest-folder\", inputs={{\"path\": \"{folder}\"}})` "
        "(its `path` is required). Approving the captured sources into the batch and starting the batch stay "
        "with the person: tell them where to do it.\n"
        "Keep their answers in mind for the whole ingest; the library's permissions apply as always."
    )
    if notes:
        text += f"\n\nWhat the person already said about it (their words):\n{notes}"
    display = f"Ingest {folder}" + (f"\n{notes}" if notes else "")
    return text, display
