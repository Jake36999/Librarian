"""Static symbol and dependency evidence for exact repository trees."""
from __future__ import annotations

import ast
import hashlib
import posixpath
from pathlib import Path, PurePosixPath

from .structure import MAX_FILE_BYTES, TEST_FILE, _files

_JS_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_SUPPORTED = (".py", *_JS_SUFFIXES)


class _PythonSymbols(ast.NodeVisitor):
    def __init__(self):
        self.namespace = []
        self.symbols = []

    def visit_definition(self, node):
        self.namespace.append(node.name)
        decorators = node.decorator_list
        start = min([node.lineno, *(part.lineno for part in decorators)])
        self.symbols.append({"name": ".".join(self.namespace), "kind": type(node).__name__,
                             "line_start": start, "line_end": node.end_lineno,
                             "column_end": node.end_col_offset, "span_kind": "definition"})
        self.generic_visit(node)
        self.namespace.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = visit_definition


def _js_symbols(raw: bytes, suffix: str):
    """Parse JS/TS declarations with a bundled grammar, without running source."""
    from tree_sitter import Language, Parser
    import tree_sitter_javascript
    import tree_sitter_typescript

    grammar = (tree_sitter_typescript.language_tsx() if suffix == ".tsx"
               else tree_sitter_typescript.language_typescript() if suffix == ".ts"
               else tree_sitter_javascript.language())
    root = Parser(Language(grammar)).parse(raw).root_node
    errors = []
    import_names = []
    dynamic = []
    kinds = {"function_declaration", "generator_function_declaration", "class_declaration",
             "interface_declaration", "type_alias_declaration", "enum_declaration",
             "variable_declarator", "method_definition"}
    symbols = []
    stack = [(root, ())]
    while stack:
        node, namespace = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            errors.append({"line_start": node.start_point.row + 1,
                           "line_end": node.end_point.row + (1 if node.end_point.column else 0)})
        next_namespace = namespace
        source = node.child_by_field_name("source") if node.type in {"import_statement", "export_statement"} else None
        if node.type == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and (function.type == "import" or
                    (function.type == "identifier" and raw[function.start_byte:function.end_byte] == b"require")):
                dynamic.append({"line": node.start_point.row + 1, "kind": "js_dynamic_import_candidate"})
                arguments = node.child_by_field_name("arguments")
                children = arguments.named_children if arguments is not None else []
                source = children[0] if len(children) == 1 else None
        if source is not None and source.type == "string":
            fragments = source.named_children
            if len(fragments) == 1 and fragments[0].type == "string_fragment":
                fragment = fragments[0]
                import_names.append(raw[fragment.start_byte:fragment.end_byte].decode("utf-8"))
            else:
                import_names.append(f"<unsupported import literal at line {source.start_point.row + 1}>")
        if node.type in kinds:
            name = node.child_by_field_name("name")
            if name is not None and name.type in {"identifier", "type_identifier", "property_identifier"}:
                local = raw[name.start_byte:name.end_byte].decode("utf-8")
                full_name = ".".join((*namespace, local))
                symbols.append({"name": full_name, "kind": node.type,
                                "line_start": node.start_point.row + 1,
                                "line_end": node.end_point.row + (1 if node.end_point.column else 0),
                                "column_end": node.end_point.column, "span_kind": "definition"})
                if node.type in {"class_declaration", "interface_declaration", "function_declaration",
                                 "generator_function_declaration", "method_definition"}:
                    next_namespace = (*namespace, local)
        stack.extend((child, next_namespace) for child in reversed(node.named_children))
    return symbols, errors, import_names, dynamic


def _python_modules(paths):
    modules = {}
    for rel in sorted(paths):
        if not rel.endswith(".py"):
            continue
        parts = list(PurePosixPath(rel).with_suffix("").parts)
        if len(parts) > 1 and parts[-1] == "__init__":
            parts.pop()
        modules.setdefault(".".join(parts), rel)
        if len(parts) > 1 and parts[0] == "src":
            modules.setdefault(".".join(parts[1:]), rel)
    return modules


def _python_refs(tree, rel, modules):
    module = min((name for name, path in modules.items() if path == rel), key=len, default="")
    package = module if rel.endswith("/__init__.py") else module.rpartition(".")[0]
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((name.name, ()) for name in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".") if package else []
                if node.level > len(parts):
                    found.append(("." * node.level + base, ()))
                    continue
                base = ".".join(filter(None, [*parts[:len(parts) - node.level + 1], base]))
            found.append((base, tuple(name.name for name in node.names)))
    for base, names in found:
        candidates = [base, *(f"{base}.{name}" for name in names)]
        targets = set()
        for name in candidates:
            if name in modules:
                parts = name.split(".")
                targets.update(modules[".".join(parts[:i])] for i in range(1, len(parts) + 1)
                               if ".".join(parts[:i]) in modules)
        yield base, targets


def _python_dynamic_imports(tree):
    """Report dynamic-import call sites as candidates, not resolved dependencies."""
    modules = {"importlib"}
    functions = {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "importlib")
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
            functions.update(alias.asname or alias.name for alias in node.names if alias.name == "import_module")
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in functions:
            found.append({"line": node.lineno, "kind": "python_dynamic_import_candidate"})
        elif (isinstance(func, ast.Attribute) and func.attr == "import_module"
              and isinstance(func.value, ast.Name) and func.value.id in modules):
            found.append({"line": node.lineno, "kind": "python_dynamic_import_candidate"})
    return sorted(found, key=lambda row: row["line"])


def _js_refs(names, rel, paths):
    for name in names:
        target = None
        if name.startswith(("./", "../")):
            base = posixpath.normpath(posixpath.join(posixpath.dirname(rel), name))
            names = [base, *(base + ext for ext in _JS_SUFFIXES),
                     *(base + "/index" + ext for ext in _JS_SUFFIXES)]
            if base.endswith((".js", ".jsx")):
                names.extend((base.rsplit(".", 1)[0] + ".ts", base.rsplit(".", 1)[0] + ".tsx"))
            target = next((candidate for candidate in names if candidate in paths), None)
        yield name, {target} if target else set()


def analyse(root: Path, *, tracked: set[str] | None = None) -> dict:
    """Read supported static sources, preserving unsupported and unreadable coverage."""
    paths = set(_files(root))
    if tracked is not None:
        paths.intersection_update(tracked)
    modules = _python_modules(paths)
    files = {}
    omitted = {}
    for rel in sorted(paths):
        suffix = PurePosixPath(rel).suffix.lower()
        if suffix not in _SUPPORTED:
            if suffix:
                omitted[rel] = "unsupported_language"
            continue
        path = root / rel
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                omitted[rel] = "linked_source"
                continue
            with path.open("rb") as handle:
                raw = handle.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                omitted[rel] = "file_budget"
                continue
            text = raw.decode("utf-8-sig")
            if suffix == ".py":
                tree = ast.parse(text)
                walk = _PythonSymbols()
                walk.visit(tree)
                symbols = walk.symbols
                parse_errors = []
                refs = list(_python_refs(tree, rel, modules))
                dynamic_imports = _python_dynamic_imports(tree)
            else:
                symbols, parse_errors, import_names, dynamic_imports = _js_symbols(raw, suffix)
                refs = list(_js_refs(import_names, rel, paths))
        except (OSError, UnicodeError, SyntaxError, ValueError, RecursionError) as exc:
            omitted[rel] = type(exc).__name__
            continue
        files[rel] = {"sha256": hashlib.sha256(raw).hexdigest(), "symbols": symbols, "imports": sorted(set().union(*(targets for _, targets in refs)) - {rel}),
                      "unresolved": sorted({name for name, targets in refs if not targets}),
                      "dynamic_imports": dynamic_imports, "parse_errors": parse_errors,
                      "chars": len(text), "test": bool(TEST_FILE.search(rel))}
    return {"files": files, "omitted": omitted}

def dependency_groups(files: dict, seeds: list[str]) -> list[list[str]]:
    """Return reachable SCCs in dependency-first order without recursive calls."""
    edges = {name: sorted(set(row["imports"]) & files.keys()) for name, row in files.items()}
    finished = []
    seen = set()
    for seed in sorted(set(seeds)):
        stack = [(seed, False)]
        while stack:
            node, done = stack.pop()
            if done:
                finished.append(node)
            elif node not in seen:
                seen.add(node)
                stack.append((node, True))
                stack.extend((child, False) for child in reversed(edges[node]))
    incoming = {node: [] for node in seen}
    for node in finished:
        for dep in edges[node]:
            incoming[dep].append(node)
    groups = []
    assigned = set()
    for node in reversed(finished):
        if node in assigned:
            continue
        group = []
        work = [node]
        assigned.add(node)
        while work:
            member = work.pop()
            group.append(member)
            for user in incoming[member]:
                if user not in assigned:
                    assigned.add(user)
                    work.append(user)
        groups.append(sorted(group))
    return list(reversed(groups))


def pack_groups(groups: list[list[str]], files: dict, max_files: int, max_chars: int) -> tuple[list[list[str]], list[list[str]]]:
    """Keep SCCs whole and stop when a prerequisite cannot fit any step."""
    steps, oversized = [], []
    current, chars = [], 0
    for group in groups:
        size = sum(files[name]["chars"] for name in group)
        impossible = (len(group) > max_files or size > max_chars
                      or any(files[name]["chars"] > 60_000 for name in group))
        if impossible or len(current) + len(group) > max_files or chars + size > max_chars:
            if current:
                steps.append(current)
                current, chars = [], 0
        if impossible:
            oversized = [group]
            break
        current.extend(group)
        chars += size
    if current:
        steps.append(current)
    return steps, oversized
