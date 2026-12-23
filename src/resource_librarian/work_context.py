"""Native, revision-accounted context artifacts, without a ToolSet dependency."""
from __future__ import annotations

import ast
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from typing import Any

from .coordination import atomic_write_text
from .registry import REGISTRY
from .rules import Refusal
from .work_ledger import WorkError, canonical, digest

SOURCE_TOOLS = {"read_file", "get_note", "read_project", "read_source_file", "read_source_section"}
# A source longer than this is delivered as parts behind durable references, never cut.
PART_CHARS = 100_000
HARD_LIMIT_CHARS = 20_000_000
SETTINGS = {"assembler_version": "librarian-native-3", "part_chars": PART_CHARS,
            "redaction": "secret-values-v1"}
TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".rst", ".csv", ".toml", ".yaml", ".yml", ".ini", ".cfg"}
SCRIPT_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
SECRET_NAME = re.compile(r"^(?:\.env(?:\..*)?|id_rsa.*|.*\.(?:pem|key|token|p12))$", re.I)
SECRET_VALUE = re.compile(r"(?im)((?:api[_-]?key|password|secret|access[_-]?token)\s*[:=]\s*)[^\s,;]+")


def page_fields(text: str, offset: int, limit: int, *, what: str, remedy_tool: str) -> dict[str, Any]:
    """One part of a long source text, with the context-manifest fields a chat read and a work
    ticket's context share: which characters
    are shown, how many there are, where the next part starts, and an omission record when
    something is left out. A source is paged, never silently cut."""
    start = max(0, int(offset or 0))
    if start and start >= len(text):
        raise TypeError(f"offset {start} is past the end of {what} ({len(text)} characters)")
    end = min(len(text), start + max(1, int(limit)))
    truncated = end < len(text)
    out: dict[str, Any] = {"text": text[start:end], "truncated": truncated, "offset": start,
                           "next_offset": end if truncated else None, "total_chars": len(text)}
    if truncated or start:
        out["omission"] = {"kind": "paged", "shown": [start, end], "total_chars": len(text),
                           "remedy": f"{remedy_tool} again with offset=next_offset"
                                     if truncated else ""}
    return out


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


GAP_REASON_CHARS = 220


def _gap_reason(result: Any) -> str:
    """Why a source read could not be supplied, with the structured cause kept.

    The refusal or error code is stated after the detail, outside the clipped text, so it survives
    however long the detail is. A detail past the limit keeps its beginning and its end: a remedy is
    usually the last sentence, and the first 220 characters alone dropped it."""
    if not isinstance(result, dict):
        return "source read refused or unavailable"
    said = redact(str(result.get("detail") or result.get("error") or ""))
    code = str(result.get("refused") or result.get("error") or "")
    if len(said) > GAP_REASON_CHARS:
        keep_end = GAP_REASON_CHARS // 3
        said = said[:GAP_REASON_CHARS - keep_end - 5].rstrip() + " ... " + said[-keep_end:].lstrip()
    out = "source read refused or unavailable" + (": " + said if said else "")
    return out + (f" [code: {code[:60]}]" if code else "")

def redact(text: str) -> str:
    return SECRET_VALUE.sub(r"\1[REDACTED]", text)


def private_write(path: Path, text: str) -> None:
    """Restrict the empty temporary file before writing source or capability data."""
    from .file_access import file_access, replace as replace_file
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name("." + path.name + "." + secrets.token_hex(8) + ".tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(descriptor)
    try:
        if os.name == "nt":
            from .keys import _owner_only
            if not _owner_only(temp):
                raise WorkError("private work state could not be restricted to its owner")
        with temp.open("w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        with file_access(path):
            replace_file(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=30)
    return result.stdout.strip() if result.returncode == 0 else ""


def discover(root: Path) -> list[str]:
    """Git's own ignore semantics, including tracked and untracked sources."""
    result = subprocess.run(["git", "-C", str(root), "ls-files", "-co", "--exclude-standard", "-z"],
                            capture_output=True, timeout=30)
    if result.returncode:
        raise WorkError("automatic discovery requires a Git root; select non-Git files explicitly")
    return sorted(set(p for p in result.stdout.decode("utf-8").split("\0") if p))


class Artifacts:
    def __init__(self, vault: Any):
        self.vault = vault
        self.folder = vault.librarian / "work" / "private"

    def put(self, value: Any, access_sources: list | None = None) -> str:
        from .work_ledger import WorkLedger
        ledger = WorkLedger(self.vault)
        with ledger.freeze():
            ledger._ignore_runtime()
        if access_sources is not None and isinstance(value, dict):
            value = {**value, "_access_sources": access_sources}
        text = canonical(value)
        key = sha(text.encode("utf-8"))
        path = self.folder / f"{key}.json"
        if not path.exists():
            private_write(path, text)
        return "work:" + key

    def get(self, reference: str) -> Any:
        if not re.fullmatch(r"work:[a-f0-9]{64}", reference):
            raise WorkError("invalid work artifact reference")
        data = (self.folder / f"{reference[5:]}.json").read_bytes()
        if sha(data) != reference[5:]:
            raise WorkError("WORK_ARTIFACT_INTEGRITY: artifact bytes changed")
        return json.loads(data)


def load_verified_artifact(ctx: Any, handle: str) -> tuple[Any, list[dict[str, Any]]]:
    """Load a `work:` artifact and re-check every embedded `_access_sources` read."""
    value = Artifacts(ctx.vault).get(handle)
    provenance: list[dict[str, Any]] = []
    for source in value.get("_access_sources", []) if isinstance(value, dict) else []:
        name = source["tool"]
        spec = REGISTRY.get(name)
        if spec.effect != "read" or name == "read_result":
            raise Refusal("WORK_ARTIFACT_ACCESS", "artifact contains an invalid source read")
        child = replace(ctx, session=None, extras={**ctx.extras, "reference_rehydration": name})
        checked = REGISTRY.call(name, source["arguments"], child)
        if checked.get("error") or checked.get("structured_result_withheld"):
            raise Refusal("WORK_ARTIFACT_ACCESS", "current source access does not permit this artifact")
        from .access import result_access
        provenance.extend(result_access(spec, source["arguments"], checked, child)["sources"])
    if not provenance:
        provenance = [{"handle": handle, "authorship": "generated"}]
    return value, provenance


def parse_status(suffix: str, raw: bytes) -> str:
    """What was actually parsed. A status never claims a parse that did not run."""
    suffix = suffix.lower()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        return "decode_failed; original_bytes_identified"
    if suffix == ".py":
        try:
            ast.parse(text)
            return "parsed_python"
        except SyntaxError:
            return "parse_failed; original_text_available"
    if suffix == ".json":
        try:
            json.loads(text)
            return "parsed_json"
        except ValueError:
            return "parse_failed; original_text_available"
    if suffix in TEXT_SUFFIXES:
        return "decoded_text; structure_not_parsed"
    if suffix in SCRIPT_SUFFIXES:
        return "not_parsed: no parser; original_text_available"
    return "not_parsed: no parser for " + (suffix or "files without a suffix") + "; original_text_available"


def split_parts(text: str, limit: int = PART_CHARS) -> list[tuple[int, str]]:
    """Whole lines in order; each part starts at a 0-based line index. A single line
    longer than the limit is its own part rather than being cut."""
    parts, current, start, size = [], [], 0, 0
    for index, line in enumerate(text.splitlines(keepends=True)):
        if current and size + len(line) > limit:
            parts.append((start, "".join(current)))
            current, start, size = [], index, 0
        current.append(line)
        size += len(line)
    if current:
        parts.append((start, "".join(current)))
    return parts


def _content(result: dict) -> str:
    if result.get("oversized_result") or result.get("truncated") or result.get("error_detail"):
        raise WorkError("source exceeds this read: select bounded sections or a smaller task")
    for key in ("content", "text", "body", "markdown", "code"):
        if isinstance(result.get(key), str):
            return result[key]
    return canonical(result)


def _default_tool(source: dict) -> str:
    """A source that names a project is a project file (LH-3, 2026-12-10: defaulting it to
    read_file looked for the path inside the library and every source came back missing)."""
    args = source.get("arguments")
    return "read_project" if isinstance(args, dict) and args.get("project") else "read_file"


def _page_identity(result: dict) -> tuple:
    return tuple(result.get(field) for field in
                 ("path", "version", "revision", "sha256", "original_sha256", "total_chars", "dirty"))


def _paged_source(child: Any, tool: str, args: dict, result: dict) -> tuple[str, dict]:
    identity = _page_identity(result)
    parts: list[str] = []
    offset = int(result.get("offset") or 0)
    total = 0
    while True:
        text = result.get("text")
        if (result.get("error") or result.get("error_detail") or result.get("is_error")
                or not isinstance(text, str)):
            raise WorkError("source page could not be read")
        if result.get("offset", 0) != offset or _page_identity(result) != identity:
            raise WorkError("source revision or page coverage changed while context was assembled; prepare again")
        total += len(text)
        if total > HARD_LIMIT_CHARS:
            raise WorkError("source exceeds the hard assembly bound; select sections")
        parts.append(text)
        next_offset = result.get("next_offset")
        if not result.get("truncated"):
            end = offset + len(text)
            available = result.get("total_chars")
            if next_offset is not None or (type(available) is int and end != available):
                raise WorkError("source page ended before its stated coverage")
            return "".join(parts), result
        if not text or type(next_offset) is not int or next_offset != offset + len(text):
            raise WorkError("source paging stopped without delivering a complete part")
        offset = next_offset
        result = REGISTRY.call(tool, {**args, "offset": offset}, child)


def assemble(ctx: Any, sources: list[dict]) -> dict:
    """Every acquisition goes through Registry: artifacts never grant read authority."""
    if not isinstance(sources, list) or not 1 <= len(sources) <= 100:
        raise WorkError("select between 1 and 100 explicit sources")
    entries, gaps, identities = [], [], set()
    for source in sources:
        identity = source.get("id", "")
        if not identity or identity in identities or not source.get("reason"):
            raise WorkError("every source needs a unique id and inclusion reason")
        identities.add(identity)
        parts: list[dict] = []
        entry = {"id": identity, "required": source.get("required", True),
                 "reason": source["reason"], "tool": source.get("tool", _default_tool(source)),
                 "arguments": source.get("arguments", {}), "status": "missing"}
        try:
            tool, args = entry["tool"], entry["arguments"]
            allowed = tool in SOURCE_TOOLS or (tool.startswith("mcp__") and
                                               tool.endswith("__compile_task_packet"))
            if not allowed:
                raise WorkError("source tool is not an approved read surface")
            if REGISTRY.get(tool).effect != "read":
                raise WorkError("context admission never executes a writing tool")
            path = Path(str(args.get("path", "")))
            if SECRET_NAME.match(path.name):
                raise WorkError("secret-bearing file excluded from context")
            if tool == "read_file":
                target = (ctx.vault.root / path).resolve()
                if not target.is_relative_to(ctx.vault.root.resolve()):
                    raise WorkError("filesystem source escapes the library; use read_project for registered roots")
                relative = target.relative_to(ctx.vault.root.resolve()).as_posix()
                ignored = bool(git(ctx.vault.root, "check-ignore", "--", relative))
                if ignored and not source.get("ignored_override"):
                    raise WorkError("ignored source needs an explicit ignored_override reason")
                entry["ignored_override"] = source.get("ignored_override", "")
                entry["revision"] = git(ctx.vault.root, "rev-parse", "HEAD")
                before_stat = target.stat()
            child = replace(ctx, extras={**ctx.extras, "active_bundle": [tool]})
            result = REGISTRY.call(tool, args, child)
            if (not isinstance(result, dict) or result.get("error") or result.get("is_error")
                    or result.get("structured_result_withheld")):
                # F-R3-16: the gap said only this, so neither the person nor the
                # Lead could see that read_project takes no 'revision'. Keep the tool's own refusal.
                raise WorkError(_gap_reason(result))
            if tool in {"read_file", "read_project", "read_source_file"} and isinstance(result.get("text"), str):
                first_offset = int(result.get("offset") or 0)
                content, result = _paged_source(child, tool, args, result)
                entry["source_view"] = {"kind": "suffix" if first_offset else "full",
                                        "start_char": first_offset,
                                        "end_char": first_offset + len(content)}
            else:
                if result.get("error_detail") or result.get("truncated"):
                    raise WorkError("source did not supply complete bounded evidence")
                content = _content(result)
            if source.get("start_line") is not None or source.get("end_line") is not None:
                start, end = source.get("start_line", 1), source.get("end_line", len(content.splitlines()))
                if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(content.splitlines()):
                    raise WorkError("selected line range is outside the source")
                content = "\n".join(content.splitlines()[start - 1:end])
                entry["selected_lines"] = {"start": start, "end": end}
            if tool.endswith("__compile_task_packet"):
                packet = json.loads(content) if isinstance(result.get("content"), str) else result
                requested = set(args.get("anchors", []))
                supplied = {a.get("ref", a.get("id", a.get("entity_id"))) for a in packet.get("anchors", [])}
                if requested - supplied:
                    raise WorkError("Geo packet omitted required anchors: " + str(sorted(requested - supplied)))
                entry["snapshot"] = packet.get("snapshot_id", packet.get("snapshot"))
            supplied = redact(content)
            entry.update(status="supplied", text=supplied,
                         delivered_sha256=sha(supplied.encode("utf-8")),
                         locator=result.get("path", args), redacted=supplied != content,
                         parse_status="text_available; structure_not_requested")
            if result.get("revision"):
                entry["revision"] = result["revision"]
            original = result.get("original_sha256", result.get("sha256"))
            if isinstance(original, str):
                entry["original_sha256"] = original
            if "dirty" in result:
                entry["dirty"] = result["dirty"]
            if tool == "read_project":
                if not entry.get("revision") or "dirty" not in entry or "original_sha256" not in entry:
                    from . import projects as _projects
                    try:
                        proj_root = _projects.root_for(
                            ctx.vault, str(args.get("project") or ""), str(args.get("repository") or "")
                        )
                    except Refusal:
                        proj_root = None
                    if proj_root is not None:
                        entry.setdefault("revision", _projects.revision(proj_root))
                        if "dirty" not in entry:
                            rel_p = str(args.get("path") or "").strip()
                            if rel_p:
                                d = _projects.file_dirty(proj_root, rel_p)
                                entry["dirty"] = bool(d) if d is not None else _projects.repo_dirty_status(proj_root)["dirty"]
                            else:
                                entry["dirty"] = _projects.repo_dirty_status(proj_root)["dirty"]
                entry.setdefault("original_sha256", entry["delivered_sha256"])
            if tool == "read_file" and target.is_file():
                # The registered call above admitted this read. Retain the original-byte
                # identity without substituting original bytes for its bounded delivery.
                raw = target.read_bytes()
                after_stat = target.stat()
                if (before_stat.st_mtime_ns, before_stat.st_size) != (after_stat.st_mtime_ns, after_stat.st_size):
                    raise WorkError("source changed while context was assembled; prepare again")
                entry["original_sha256"] = sha(raw)
                entry["dirty"] = bool(git(ctx.vault.root, "status", "--porcelain", "--", relative))
                entry["parse_status"] = parse_status(target.suffix, raw)
            entry["content_key"] = digest([entry["tool"], entry["arguments"], entry.get("selected_lines"),
                                           entry.get("original_sha256"), entry["delivered_sha256"]])
            if len(supplied) > PART_CHARS:
                origin = entry.get("selected_lines", {}).get("start", 1)
                for number, (first, chunk) in enumerate(split_parts(supplied), start=1):
                    lines = chunk.count("\n") + (0 if chunk.endswith("\n") else 1)
                    parts.append({**{k: v for k, v in entry.items() if k not in {"text", "selected_lines"}},
                                  "id": f"{identity}#part{number}", "part_of": identity, "required": False,
                                  "text": chunk, "delivered_sha256": sha(chunk.encode("utf-8")),
                                  "selected_lines": {"start": origin + first, "end": origin + first + lines - 1}})
                entry.update(status="split", text="", parts=[part["id"] for part in parts])
        except (ValueError, OSError, TypeError) as exc:
            entry["gap"] = str(exc)[:300]
            entry["status"] = "missing"
            if entry["required"]:
                gaps.append(identity)
        entries.append(entry)
        entries.extend(parts)
    delivered = [s for s in entries if s["status"] in {"supplied", "split"} and not s.get("part_of")]
    artifact = {"schema_version": 1, "assembler_version": SETTINGS["assembler_version"],
                "settings": SETTINGS, "sources": entries, "required_gaps": gaps,
                "complete": not gaps, "source_count": len(entries) - sum(bool(s.get("part_of")) for s in entries),
                # Which delivered sources came from a modified working copy, and which could
                # not be checked (FND-29): research and implementation tickets alike record it.
                "dirty_state": {"dirty": [s["id"] for s in delivered if s.get("dirty") is True],
                                "unknown": [s["id"] for s in delivered
                                            if "dirty" in s and s["dirty"] is None]},
                # The same content hashes under the same settings give the same artifact.
                "reuse_key": digest({"settings": SETTINGS,
                                     "sources": sorted(s["content_key"] for s in delivered)})}
    artifact["manifest_sha256"] = digest(artifact)
    store = Artifacts(ctx.vault)
    existing = store.folder / (sha(canonical({**artifact, "_access_sources": [
        {"tool": s["tool"], "arguments": s["arguments"]} for s in delivered]}).encode("utf-8")) + ".json")
    reused = existing.exists()
    artifact["reference"] = store.put(artifact, [
        {"tool": s["tool"], "arguments": s["arguments"]} for s in delivered])
    artifact["reused"] = reused
    return artifact


def check_extracts(context: dict, result: dict) -> list[str]:
    """Quotation presence is checked here; relevance/support belong to Oracle."""
    supplied = {s["id"]: s for s in context["sources"] if s["status"] == "supplied"}
    parts_of = {s["id"]: s.get("parts", []) for s in context["sources"] if s["status"] == "split"}
    covered, errors = set(), []
    for item in result.get("extracts", []):
        source = supplied.get(item.get("source_id"))
        quote = item.get("quote", "")
        if not source or not quote or quote not in source["text"]:
            errors.append("extract is not present in its supplied source")
        elif not item.get("locator"):
            errors.append("extract has no locator")
        else:
            position = source["text"].find(quote)
            claimed = item["locator"]
            line = re.fullmatch(r"lines?\s+(\d+)(?:\s*[-–:]\s*(\d+))?", str(claimed), re.I)
            if line:
                start, end = int(line[1]), int(line[2] or line[1])
                origin = source.get("selected_lines", {}).get("start", 1)
                lines = source["text"].splitlines()
                if start < origin or quote not in "\n".join(lines[start - origin:end - origin + 1]):
                    errors.append("extract line locator does not contain its quote")
                    continue
            item["claimed_locator"] = claimed
            item["locator"] = {"source_id": source["id"],
                "delivered_sha256": source.get("delivered_sha256"),
                "start_char": position, "end_char": position + len(quote),
                "source_locator": source.get("locator"), "representation": "supplied_text"}
            item["locator_verified"] = True
            covered.add(item["source_id"])
    for source in context["sources"]:
        # A split source is covered by a useful extract from any of its parts.
        if source["required"] and source["id"] not in covered and not covered & set(parts_of.get(source["id"], [])):
            errors.append("missing useful extract: " + source["id"])
    return errors


def coverage_ledger(context: dict, result: dict) -> list[dict]:
    """One row per delivered source: its extract, locator, finding, counterevidence, status."""
    rows = []
    counter = [c for c in result.get("counterevidence", []) if isinstance(c, (str, dict))]
    for source in context["sources"]:
        if source.get("part_of"):
            continue
        ids = {source["id"], *source.get("parts", [])}
        extracts = [e for e in result.get("extracts", []) if e.get("source_id") in ids]
        mentions = [c for c in counter if any(i in canonical(c) for i in ids)]
        verified = [e for e in extracts if e.get("locator_verified")]
        rows.append({"source_id": source["id"], "required": source["required"],
                     "delivery": source["status"], "parts": len(source.get("parts", [])),
                     "extract": verified[0]["quote"] if verified else None,
                     "locator": verified[0]["locator"] if verified else None,
                     "finding": verified[0].get("use") if verified else None,
                     "extracts": len(verified), "counterevidence": mentions,
                     "status": ("covered" if verified else
                                "not_delivered" if source["status"] == "missing" else "no_useful_extract")})
    return rows
