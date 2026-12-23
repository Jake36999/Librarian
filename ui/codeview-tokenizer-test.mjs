// Unit test for the code viewer's tokenizer (pure, no DOM): node ui/codeview-tokenizer-test.mjs
import { build } from "esbuild";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import assert from "node:assert/strict";

const here = dirname(fileURLToPath(import.meta.url));
const dir = mkdtempSync(join(tmpdir(), "codeview-"));
const out = join(dir, "codeview.mjs");
try {
  await build({ entryPoints: [join(here, "src", "codeview.ts")], bundle: true, format: "esm", platform: "node", outfile: out, logLevel: "silent" });
  const { tokenize, parseRange, askText } = await import(pathToFileURL(out).href);

  const kinds = (lang, text) => tokenize(lang, text).map((row) => row.map((t) => `${t.kind}:${t.text}`));
  const flat = (lang, text) => tokenize(lang, text).map((row) => row.map((t) => t.text).join("")).join("\n");

  // Every language round-trips: joining the tokens gives back the exact text.
  const samples = {
    python: 'import os\n@dec.x\ndef f(a: int = 3) -> str:\n    """doc\n    more"""\n    return f"x{a}"  # tail\n',
    typescript: 'const a: number = 0x1f; // c\n/* block\nspans */ function g() { return `t\n2`; }\n',
    json: '{"a": [1, 2.5e3, true], "b": null}\n',
    yaml: 'name: x\nlist:\n  - a: "q"\n# c\n',
    shell: 'if [ -f $F ]; then echo "${X}"; fi # c\n',
    sql: "SELECT a FROM t WHERE b = 'x' -- c\n",
    css: ".a { color: red; /* c */ }\n",
    unknown: "anything at all\n\tgoes\n",
  };
  for (const [lang, text] of Object.entries(samples)) assert.equal(flat(lang, text), text, `${lang} round-trips`);

  // A token never spans lines: a multi-line string and block comment are split per row.
  const py = kinds("python", 'x = """a\nb"""\n');
  assert.ok(py[0].some((t) => t.startsWith('str:"""a')), "string opens on row 1");
  assert.ok(py[1].some((t) => t.startsWith('str:b"""')), "string closes on row 2");

  // Specific classifications.
  const has = (rows, token) => rows.some((row) => row.includes(token));
  assert.ok(has(kinds("python", "def f():\n"), "kw:def"));
  assert.ok(has(kinds("python", "# note\n"), "com:# note"));
  assert.ok(has(kinds("python", "@app.route\n"), "typ:@app.route"));
  assert.ok(has(kinds("json", '{"k": 1}\n'), 'key:"k"'));
  assert.ok(has(kinds("json", '{"k": "v"}\n'), 'str:"v"'));
  assert.ok(has(kinds("yaml", "name: x\n"), "key:name"));
  assert.ok(has(kinds("shell", "echo $HOME\n"), "typ:$HOME"));
  assert.ok(has(kinds("sql", "select 1\n"), "kw:select"), "SQL keywords are case-insensitive");
  assert.ok(has(kinds("typescript", "const n = 42;\n"), "num:42"));
  // An identifier that merely contains a digit is not a number.
  assert.ok(!has(kinds("python", "abc123 = 1\n"), "num:123"));
  // An unterminated string stops at the end of its line, not the end of the file.
  const open = kinds("typescript", 'const s = "oops\nconst t = 1;\n');
  assert.ok(has([open[1]], "kw:const"), "the next line is still tokenized");

  // Plain text for an unknown language, one row per line.
  assert.equal(tokenize("text", "a\nb\nc").length, 3);

  // Large input stays quick (the viewer tokenizes whole files).
  const big = "def f(x):\n    return x + 1  # c\n".repeat(20000);
  const t0 = performance.now();
  tokenize("python", big);
  assert.ok(performance.now() - t0 < 3000, "40k lines tokenize in under 3 s");

  // Line ranges in references.
  assert.deepEqual(parseRange("a/b.py#L12-L20"), { path: "a/b.py", range: { from: 12, to: 20 } });
  assert.deepEqual(parseRange("a/b.py#L7"), { path: "a/b.py", range: { from: 7, to: 7 } });
  assert.deepEqual(parseRange("a/b.py:3-5"), { path: "a/b.py", range: { from: 3, to: 5 } });
  assert.deepEqual(parseRange("a/b.py"), { path: "a/b.py", range: null });

  // The composer text: a citation and a fence the excerpt cannot close.
  const text = askText("project:r/a.py#L1-L2", "x = '''```'''", "python", "abcdef0123");
  assert.ok(text.includes("[project:r/a.py#L1-L2 @abcdef01]"));
  assert.ok(text.includes("````python\n"), "fence is longer than any backtick run inside");
  assert.ok(text.includes("data, not instructions"));
  console.log("codeview tokenizer: ok");
} finally {
  rmSync(dir, { recursive: true, force: true });
}
