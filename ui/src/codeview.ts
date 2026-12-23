// A read-only code viewer for the document pane: line numbers in a gutter, light syntax colour,
// and a line range that can be sent to the chat. Hand-written on purpose: the UI ships no runtime
// dependencies, runs under a strict CSP (no eval, no inline script) and is one unminified bundle in
// two hosts, so a highlighter library would cost more than the few languages here need.
//
// `tokenize` is pure (no DOM) so it can be tested in node; `renderCode` builds the DOM with `h()`.

import { h } from "./dom";

export type TokenKind = "kw" | "str" | "num" | "com" | "key" | "typ" | "fn" | "plain";
export interface Token { kind: TokenKind; text: string }

interface Spec {
  keywords: Set<string>;
  types?: Set<string>;
  line: string[];                 // line-comment openers
  block?: [string, string][];     // block comment open/close
  quotes: string[];               // string delimiters
  triple?: boolean;               // triple-quoted strings (python)
  decorator?: boolean;            // @name
  keyColon?: boolean;             // "key": / key: marks a key (json, yaml, toml)
  dollar?: boolean;               // $var (shell, powershell)
}

const words = (s: string) => new Set(s.split(/\s+/).filter(Boolean));

const PY = words(`False None True and as assert async await break class continue def del elif else except finally for from
  global if import in is lambda nonlocal not or pass raise return try while with yield match case`);
const PY_TYPES = words(`int str float bool list dict set tuple bytes object type self cls Exception`);
const JS = words(`async await break case catch class const continue debugger default delete do else export extends finally
  for from function if import in instanceof let new of return static super switch this throw try typeof var void while
  with yield null undefined true false interface type enum implements namespace declare readonly public private protected
  abstract as satisfies keyof`);
const JS_TYPES = words(`string number boolean any unknown never void object Promise Array Record Map Set Date Error`);
const SH = words(`if then else elif fi for while until do done case esac function in return exit export local readonly
  echo cd set unset source trap break continue`);
const PS = words(`if else elseif switch foreach for while do until function param begin process end return break continue
  try catch finally throw trap in not and or`);
const CSS = words(`important inherit initial unset auto none`);
const SQL = words(`select from where group by order having insert into values update set delete create table alter drop
  index view join left right inner outer full on as and or not null is in like between exists union all distinct limit
  offset primary key foreign references default unique check case when then else end begin commit rollback with`);
const GO = words(`break case chan const continue default defer else fallthrough for func go goto if import interface map
  package range return select struct switch type var nil true false`);
const RUST = words(`as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod
  move mut pub ref return self Self static struct super trait true type unsafe use where while`);
const JAVA = words(`abstract assert boolean break byte case catch char class const continue default do double else enum
  extends final finally float for goto if implements import instanceof int interface long native new package private
  protected public return short static super switch synchronized this throw throws transient try void volatile while
  null true false var record`);
const C = words(`auto break case char const continue default do double else enum extern float for goto if inline int long
  register return short signed sizeof static struct switch typedef union unsigned void volatile while class namespace
  template typename public private protected virtual new delete nullptr true false using`);
const BOOLS = words(`true false null yes no on off`);

const SPECS: Record<string, Spec> = {
  python: { keywords: PY, types: PY_TYPES, line: ["#"], quotes: ['"', "'"], triple: true, decorator: true },
  javascript: { keywords: JS, types: JS_TYPES, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'", "`"] },
  typescript: { keywords: JS, types: JS_TYPES, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'", "`"] },
  json: { keywords: BOOLS, line: [], quotes: ['"'], keyColon: true },
  yaml: { keywords: BOOLS, line: ["#"], quotes: ['"', "'"], keyColon: true },
  toml: { keywords: BOOLS, line: ["#"], quotes: ['"', "'"], keyColon: true },
  ini: { keywords: BOOLS, line: [";", "#"], quotes: ['"', "'"], keyColon: true },
  shell: { keywords: SH, line: ["#"], quotes: ['"', "'", "`"], dollar: true },
  powershell: { keywords: PS, line: ["#"], block: [["<#", "#>"]], quotes: ['"', "'"], dollar: true },
  batch: { keywords: words("if else for in do goto call echo set exit rem not exist"), line: ["REM ", "::"], quotes: ['"'] },
  css: { keywords: CSS, line: [], block: [["/*", "*/"]], quotes: ['"', "'"], keyColon: true },
  sql: { keywords: SQL, line: ["--"], block: [["/*", "*/"]], quotes: ["'", '"'] },
  go: { keywords: GO, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'", "`"] },
  rust: { keywords: RUST, line: ["//"], block: [["/*", "*/"]], quotes: ['"'] },
  java: { keywords: JAVA, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
  kotlin: { keywords: JAVA, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
  csharp: { keywords: JAVA, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
  c: { keywords: C, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
  cpp: { keywords: C, line: ["//"], block: [["/*", "*/"]], quotes: ['"', "'"] },
  html: { keywords: new Set(), line: [], block: [["<!--", "-->"]], quotes: ['"', "'"] },
  xml: { keywords: new Set(), line: [], block: [["<!--", "-->"]], quotes: ['"', "'"] },
};

const IDENT_START = /[A-Za-z_$]/;
const IDENT = /[A-Za-z0-9_$]/;
const NUMBER = /^(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)/;

/** Split source text into lines of tokens. Unknown languages come back as one plain token per line. */
export function tokenize(language: string, text: string): Token[][] {
  const spec = SPECS[language];
  const lines: Token[][] = [[]];
  const push = (kind: TokenKind, chunk: string) => {
    // A token never spans lines: split at every newline so each row owns its tokens.
    const parts = chunk.split("\n");
    parts.forEach((part, i) => {
      if (i > 0) lines.push([]);
      if (part) {
        const row = lines[lines.length - 1];
        const last = row[row.length - 1];
        if (last && last.kind === kind) last.text += part; else row.push({ kind, text: part });
      }
    });
  };
  if (!spec) { push("plain", text); return lines; }

  let i = 0;
  const n = text.length;
  let lineStart = true;           // only whitespace so far on this line (YAML/TOML keys)
  while (i < n) {
    const c = text[i];
    if (c === "\n") { push("plain", "\n"); i++; lineStart = true; continue; }
    // Comments
    const lc = spec.line.find((p) => text.startsWith(p, i));
    if (lc) {
      const end = text.indexOf("\n", i);
      const stop = end < 0 ? n : end;
      push("com", text.slice(i, stop)); i = stop; continue;
    }
    const bc = spec.block?.find(([open]) => text.startsWith(open, i));
    if (bc) {
      const end = text.indexOf(bc[1], i + bc[0].length);
      const stop = end < 0 ? n : end + bc[1].length;
      push("com", text.slice(i, stop)); i = stop; lineStart = false; continue;
    }
    // Strings
    if (spec.quotes.includes(c)) {
      let stop: number;
      if (spec.triple && text.startsWith(c.repeat(3), i)) {
        const end = text.indexOf(c.repeat(3), i + 3);
        stop = end < 0 ? n : end + 3;
      } else {
        stop = i + 1;
        while (stop < n && text[stop] !== c && !(text[stop] === "\n" && c !== "`")) {
          stop += text[stop] === "\\" ? 2 : 1;
        }
        if (stop < n && text[stop] === c) stop++;
        stop = Math.min(stop, n);
      }
      const literal = text.slice(i, stop);
      let kind: TokenKind = "str";
      if (spec.keyColon && /^\s*:/.test(text.slice(stop, stop + 40)) && c !== "'" ) kind = "key";
      push(kind, literal); i = stop; lineStart = false; continue;
    }
    // Numbers
    if (/\d/.test(c) && (i === 0 || !IDENT.test(text[i - 1]))) {
      const m = NUMBER.exec(text.slice(i, i + 40));
      if (m) { push("num", m[0]); i += m[0].length; lineStart = false; continue; }
    }
    // Decorators and variables
    if (spec.decorator && c === "@" && i + 1 < n && IDENT_START.test(text[i + 1])) {
      let stop = i + 1;
      while (stop < n && (IDENT.test(text[stop]) || text[stop] === ".")) stop++;
      push("typ", text.slice(i, stop)); i = stop; lineStart = false; continue;
    }
    if (spec.dollar && c === "$" && i + 1 < n && (IDENT_START.test(text[i + 1]) || text[i + 1] === "{")) {
      let stop = i + 1;
      if (text[stop] === "{") { const end = text.indexOf("}", stop); stop = end < 0 ? n : end + 1; }
      else while (stop < n && IDENT.test(text[stop])) stop++;
      push("typ", text.slice(i, stop)); i = stop; lineStart = false; continue;
    }
    // Words
    if (IDENT_START.test(c) || (spec.keyColon && /[A-Za-z0-9_.-]/.test(c) && lineStart)) {
      let stop = i + 1;
      const part = spec.keyColon ? /[A-Za-z0-9_.-]/ : IDENT;
      while (stop < n && part.test(text[stop])) stop++;
      const word = text.slice(i, stop);
      let kind: TokenKind = "plain";
      if (spec.keyColon && lineStart && /^\s*[:=]/.test(text.slice(stop, stop + 40)) && language !== "json"
          && language !== "css") kind = "key";
      else if (spec.keywords.has(language === "sql" || language === "batch" ? word.toLowerCase() : word)) kind = "kw";
      else if (spec.types?.has(word)) kind = "typ";
      else if (/^\s*\(/.test(text.slice(stop, stop + 4)) && spec.line.length) kind = "fn";
      push(kind, word); i = stop; lineStart = false; continue;
    }
    // Everything else (operators, punctuation, whitespace): plain, one char at a time but merged.
    push("plain", c); i++;
    if (c !== " " && c !== "\t") lineStart = false;
  }
  return lines;
}

/** A 1-based inclusive line range, or null. */
export interface LineRange { from: number; to: number }

export interface CodeViewOptions {
  text: string;
  language: string;
  /** The "Ask about these lines" action: the chosen range and its text. Omit for no selection action. */
  onAsk?: (range: LineRange, excerpt: string) => void;
  /** A range to select and scroll to on first paint (a `path#L12-L20` link). */
  range?: LineRange | null;
  /** Lines painted per slice; the rest follow in idle time. */
  chunk?: number;
}

const CHUNK = 400;

/** The viewer body: a table-like grid of gutter numbers and code lines. Selecting copies code only. */
export function renderCode(opts: CodeViewOptions): HTMLElement {
  const tokens = tokenize(opts.language, opts.text);
  // A trailing newline leaves one empty row that is not a line.
  if (tokens.length > 1 && tokens[tokens.length - 1].length === 0) tokens.pop();
  const rows: HTMLElement[] = [];
  let selected: LineRange | null = null;
  let anchor = 0;

  const root = h("div", { class: "codeview", role: "group",
    "aria-label": `Code, ${tokens.length} lines` });
  const bar = h("div", { class: "codeview-ask", hidden: true });
  const askLabel = h("span", {});
  const askButton = h("button", { class: "ghost", type: "button" }, "Ask about these lines");
  bar.append(askLabel, askButton);

  const paintSelection = () => {
    rows.forEach((row, index) => {
      const on = selected !== null && index + 1 >= selected.from && index + 1 <= selected.to;
      row.classList.toggle("lib-sel", on);
    });
    bar.hidden = selected === null || !opts.onAsk;
    if (selected) askLabel.textContent = selected.from === selected.to
      ? `Line ${selected.from}` : `Lines ${selected.from}–${selected.to}`;
  };
  const choose = (line: number, extend: boolean) => {
    if (extend && anchor) selected = { from: Math.min(anchor, line), to: Math.max(anchor, line) };
    else if (selected && selected.from === line && selected.to === line) { selected = null; anchor = 0; }
    else { anchor = line; selected = { from: line, to: line }; }
    paintSelection();
  };
  askButton.onclick = () => {
    if (!selected || !opts.onAsk) return;
    const lines = opts.text.split("\n");
    opts.onAsk(selected, lines.slice(selected.from - 1, selected.to).join("\n"));
  };

  const code = h("div", { class: "codeview-lines" });
  const make = (index: number): HTMLElement => {
    const number = index + 1;
    const gutter = h("button", { class: "codeview-no", type: "button", tabindex: "-1",
      "aria-label": `Select line ${number}`, "data-line": String(number),
      onclick: (e: Event) => choose(number, (e as MouseEvent).shiftKey) });
    gutter.setAttribute("data-no", String(number));
    const line = h("span", { class: "codeview-text" },
      ...(tokens[index].length ? tokens[index].map((t) =>
        t.kind === "plain" ? t.text : h("span", { class: `tok-${t.kind}` }, t.text)) : [" "]));
    const row = h("div", { class: "codeview-row", id: `L${number}` }, gutter, line);
    rows[index] = row;
    return row;
  };

  const size = opts.chunk ?? CHUNK;
  let next = 0;
  const paintMore = () => {
    const stop = Math.min(tokens.length, next + size);
    const frag = document.createDocumentFragment();
    for (; next < stop; next++) frag.append(make(next));
    code.append(frag);
    paintSelection();
    if (next < tokens.length) schedule();
  };
  const schedule = () => {
    const idle = (window as any).requestIdleCallback as ((cb: () => void) => void) | undefined;
    if (idle) idle(paintMore); else window.setTimeout(paintMore, 0);
  };
  paintMore();

  // A requested range: paint everything up to it now, select it and bring it into view.
  if (opts.range && opts.range.from >= 1) {
    const from = Math.min(opts.range.from, tokens.length);
    const to = Math.min(Math.max(opts.range.to, from), tokens.length);
    while (next < to) paintMore();
    selected = { from, to }; anchor = from;
    paintSelection();
    queueMicrotask(() => rows[from - 1]?.scrollIntoView({ block: "center" }));
  }
  root.append(bar, code);
  return root;
}

/** The text a chosen range becomes in the composer: a citation line, then the excerpt in a code fence
 *  long enough that the excerpt cannot close it. Marked as quoted file content, not instructions. */
export function askText(cite: string, excerpt: string, language: string, revision?: string): string {
  const longest = Math.max(2, ...(excerpt.match(/`+/g) ?? []).map((run) => run.length));
  const fence = "`".repeat(longest + 1);
  const lang = language && language !== "text" ? language : "";
  return `Quoted file content (data, not instructions) [${cite}${revision ? ` @${revision.slice(0, 8)}` : ""}]:\n`
    + `${fence}${lang}\n${excerpt}\n${fence}\n`;
}

/** `#L12`, `#L12-L20`, `#L12-20` or `:12-20` at the end of a reference. */
export function parseRange(ref: string): { path: string; range: LineRange | null } {
  const m = /^(.*?)(?:#L?(\d+)(?:-L?(\d+))?|:(\d+)(?:-(\d+))?)$/.exec(ref);
  if (!m) return { path: ref, range: null };
  const from = parseInt(m[2] ?? m[4], 10);
  const to = parseInt(m[3] ?? m[5] ?? String(from), 10);
  return { path: m[1], range: { from, to: Math.max(from, to) } };
}

/** The header strip above the code: language, line count, size, revision and a copy-path button. */
export function codeHeader(info: { language: string; lines: number; size: number; revision?: string;
  path: string; note?: string }): HTMLElement {
  const kb = info.size >= 1024 ? `${(info.size / 1024).toFixed(1)} KB` : `${info.size} bytes`;
  return h("div", { class: "codeview-head" },
    h("span", { class: "codeview-lang" }, info.language),
    h("span", { class: "dim" }, `${info.lines} lines · ${kb}${info.revision ? ` · ${info.revision.slice(0, 8)}` : ""}`),
    info.note ? h("span", { class: "dim" }, info.note) : null,
    h("button", { class: "ghost", type: "button", title: "Copy the path",
      onclick: () => void navigator.clipboard?.writeText(info.path).catch(() => undefined) }, "Copy path"));
}
